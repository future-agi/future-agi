"""Feed-path CH span reads must not OOM under FINAL.

The feed detail / list / trends / traces surface fans out into several
``FROM spans FINAL WHERE <trace_id | id | session> = X`` rollup reads whose only
prefilter is a bloom skip index — which CH 25.3 disables under FINAL by default.
Without ``use_skip_indexes_if_final`` each degrades to a full in-order merge over
every part (seconds each, run serially) and OOMs (code 241) on a tenant with
volume.

Mirrors ``test_span_reader_point_read_oom.py``: a real 9 GiB OOM can't run in
test-CH, so these pin the two levers that prevent the unpruned merge —
(A) the skip-index setting is on and the ``is_deleted = 0`` predicate (which,
alongside the setting, arms the ``is_deleted`` minmax resurrection bug; the 2-arg
ReplacingMergeTree drops deleted rows under FINAL anyway) is off; and
(B) where the caller knows the tenant, a ``project_id`` predicate is threaded so
the primary-key prefix prunes too. A revert of either fails here, not as a prod
OOM.
"""

from datetime import UTC, datetime

import pytest

from tracer.services.clickhouse.v2.span_reader import (
    _FEED_TRACE_BATCH_SIZE,
    _FEED_TRACE_SINGLE_READ_MIN,
    CHSpanReader,
)


class _RecordingClient:
    """Captures the SQL + settings of the last query; returns no rows."""

    def __init__(self):
        self.sql = None
        self.params = None
        self.settings = None

    def query(self, sql, parameters=None, settings=None):
        self.sql = sql
        self.params = parameters or {}
        self.settings = settings or {}

        class _Result:
            result_rows = []

        return _Result()


def _reader_with(client) -> CHSpanReader:
    # Bypass __init__ (opens a real CH connection) and inject the fake.
    reader = CHSpanReader.__new__(CHSpanReader)
    reader._client = client
    return reader


def _assert_final_oom_safe(client, key_predicate):
    # Lever A: skip indexes re-enabled under FINAL (else full-table merge -> OOM)
    assert client.settings.get("use_skip_indexes_if_final") == 1
    # Lever A: the is_deleted=0 predicate is dropped (redundant under FINAL;
    # keeping it alongside the setting arms the is_deleted minmax resurrection bug)
    assert "is_deleted = 0" not in client.sql
    # still prunes on the stable bloom-indexed column
    assert key_predicate in client.sql


def test_distinct_end_users_is_final_oom_safe():
    client = _RecordingClient()
    _reader_with(client).distinct_end_users_by_trace_ids(["t1", "t2"])
    _assert_final_oom_safe(client, "trace_id IN %(tids)s")
    # Lever B not requested -> no project predicate
    assert "project_id IN" not in client.sql


def test_distinct_end_users_prunes_by_project():
    client = _RecordingClient()
    _reader_with(client).distinct_end_users_by_trace_ids(["t1"], ["p1"])
    _assert_final_oom_safe(client, "trace_id IN %(tids)s")
    assert "project_id IN %(pids)s" in client.sql
    assert client.params.get("pids") == ("p1",)


def test_distinct_end_users_batches_large_issue_without_losing_users():
    class BoundedClient:
        def __init__(self):
            self.batches = []

        def query(self, sql, parameters=None, settings=None):
            tids = parameters["tids"]
            assert len(tids) <= 1000
            assert parameters["pids"] == ("p1",)
            assert settings["use_skip_indexes_if_final"] == 1
            self.batches.append(tids)

            class Result:
                result_rows = [(tid, "user-1") for tid in tids]

            return Result()

    client = BoundedClient()
    trace_ids = [f"trace-{i}" for i in range(2501)]

    result = _reader_with(client).distinct_end_users_by_trace_ids(trace_ids, ["p1"])

    assert [len(batch) for batch in client.batches] == [1000, 1000, 501]
    assert set().union(*map(set, client.batches)) == set(trace_ids)
    assert result == {tid: {"user-1"} for tid in trace_ids}


def test_trace_session_ids_is_final_oom_safe():
    client = _RecordingClient()
    _reader_with(client).trace_session_ids_by_trace_ids(["t1"])
    _assert_final_oom_safe(client, "trace_id IN %(trace_ids)s")
    assert "project_id IN" not in client.sql


def test_trace_session_ids_prunes_by_project():
    client = _RecordingClient()
    _reader_with(client).trace_session_ids_by_trace_ids(["t1"], ["p1"])
    _assert_final_oom_safe(client, "trace_id IN %(trace_ids)s")
    assert "project_id IN %(project_ids)s" in client.sql


def test_trace_session_ids_batches_large_issue_and_keeps_first_root():
    class BoundedClient:
        def __init__(self):
            self.batches = []

        def query(self, sql, parameters=None, settings=None):
            tids = parameters["trace_ids"]
            assert len(tids) <= 1000
            assert parameters["project_ids"] == ("p1",)
            self.batches.append(tids)

            class Result:
                result_rows = [(tid, "session-1") for tid in tids]

            return Result()

    client = BoundedClient()
    trace_ids = [f"trace-{i}" for i in range(2501)]

    result = _reader_with(client).trace_session_ids_by_trace_ids(trace_ids, ["p1"])

    assert [len(batch) for batch in client.batches] == [1000, 1000, 501]
    assert result == dict.fromkeys(trace_ids, "session-1")


class _BatchLogClient(_RecordingClient):
    """Also keeps the number of trace ids each statement was given."""

    def __init__(self):
        super().__init__()
        self.batches = []

    def query(self, sql, parameters=None, settings=None):
        self.batches.append(len(parameters.get("tids") or parameters["trace_ids"]))
        return super().query(sql, parameters, settings)


# The Feed reads that take every member trace of the clusters in scope, with the
# name each binds the ids under.
_MEMBER_TRACE_READS = [
    ("distinct_end_users_by_trace_ids", "tids"),
    ("trace_session_ids_by_trace_ids", "trace_ids"),
]


@pytest.mark.parametrize(("method", "ids_param"), _MEMBER_TRACE_READS)
def test_many_member_traces_are_one_bounded_read(method, ids_param):
    """Past the threshold one statement answers for every id: no FINAL merge per
    1,000 traces, scoped to the projects, and stopped by the server."""
    client = _BatchLogClient()
    trace_ids = [f"trace-{i}" for i in range(_FEED_TRACE_SINGLE_READ_MIN + 1)]

    getattr(_reader_with(client), method)(trace_ids, ["p1"])

    assert client.batches == [len(trace_ids)]
    assert set(client.params[ids_param]) == set(trace_ids)
    assert "spans FINAL" not in client.sql
    assert "project_id IN %(" in client.sql
    # Without FINAL the newest version is chosen before deleted rows are left out.
    assert client.sql.index("argMax(") < client.sql.index(" = 0")
    # A UUID literal is about 40 bytes of statement text.
    assert client.settings["max_query_size"] > 40 * len(trace_ids)
    assert client.settings["max_execution_time"] > 0


@pytest.mark.parametrize(("method", "_ids_param"), _MEMBER_TRACE_READS)
@pytest.mark.parametrize("case", ["no-project", "server-locked"])
def test_member_trace_reads_stay_batched_without_scope_or_settings(
    method, _ids_param, case
):
    """One read needs a project to prune by, and a client that may raise the
    statement-size limit for its id list."""
    client = _BatchLogClient()
    client.server_enforced_readonly = case == "server-locked"
    trace_ids = [f"trace-{i}" for i in range(_FEED_TRACE_SINGLE_READ_MIN + 1)]

    getattr(_reader_with(client), method)(
        trace_ids, None if case == "no-project" else ["p1"]
    )

    assert sum(client.batches) == len(trace_ids)
    assert max(client.batches) == _FEED_TRACE_BATCH_SIZE


def test_per_trace_root_span_start_times_is_final_oom_safe():
    client = _RecordingClient()
    _reader_with(client).per_trace_root_span_start_times(["t1"])
    _assert_final_oom_safe(client, "trace_id IN %(tids)s")
    assert "project_id IN" not in client.sql


def test_per_trace_root_span_start_times_prunes_by_project():
    client = _RecordingClient()
    _reader_with(client).per_trace_root_span_start_times(["t1"], ["p1"])
    _assert_final_oom_safe(client, "trace_id IN %(tids)s")
    assert "project_id IN %(pids)s" in client.sql


def test_per_trace_aggregate_is_final_oom_safe():
    client = _RecordingClient()
    _reader_with(client).per_trace_aggregate(["t1"])
    _assert_final_oom_safe(client, "trace_id IN %(tids)s")


def test_session_trace_ids_is_final_oom_safe():
    client = _RecordingClient()
    # session_trace_ids is already project-scoped (project_id = %(p)s); it just
    # missed the skip-index setting + carried the is_deleted predicate.
    _reader_with(client).session_trace_ids("p1", "s1")
    _assert_final_oom_safe(client, "spans.project_id = %(p)s")


def test_list_by_session_refuses_an_unscoped_read():
    # A session id can be held by several tenants: no project, no SQL.
    from tracer.services.clickhouse.v2.span_reader import UnscopedSpanReadError

    client = _RecordingClient()
    with pytest.raises(UnscopedSpanReadError):
        _reader_with(client).list_by_session("s1")
    assert client.sql is None


def test_list_by_session_prunes_by_project_when_supplied():
    client = _RecordingClient()
    _reader_with(client).list_by_session("s1", project_id="p1")
    assert "spans.project_id = %(project_id)s" in client.sql
    assert client.params == {"session_id": "s1", "project_id": "p1"}


def test_totals_by_trace_ids_prunes_by_project():
    # totals_by_trace_ids is NON-FINAL (analytics convention) so it gets no
    # skip-index setting; the only lever here is project-prefix pruning
    # (Lever B) for the Traces-tab per-trace totals.
    client = _RecordingClient()
    _reader_with(client).totals_by_trace_ids(["t1"], ["p1"])
    assert "FINAL" not in client.sql
    # Enforce the exception, don't just comment it: this reader is NON-FINAL so
    # the engine won't drop deleted rows for it. Both halves take each span's
    # newest version first and drop deleted ones after it; filtering in the
    # scan would bring a deleted span's older version back.
    assert (
        "argMax(tuple(prompt_tokens, completion_tokens, is_deleted), _version) "
        "AS newest" in client.sql
    )
    assert client.sql.count("GROUP BY project_id, trace_id, id") == 2
    assert "WHERE newest.3 = 0 GROUP BY trace_id" in client.sql
    assert "HAVING latest_is_deleted = 0" in client.sql
    assert "AND is_deleted = 0" not in client.sql
    assert "sum(latency_ms)" not in client.sql
    assert "argMax(parent_span_id, _version)" in client.sql
    assert "_peerdb_version" not in client.sql
    assert "AND parent_span_id = ''" in client.sql
    assert client.settings.get("use_skip_indexes_if_final") is None
    # The token scan and both root-latency scans are each bounded on their own.
    assert client.sql.count("trace_id IN %(trace_ids)s") == 3
    assert client.sql.count("project_id IN %(project_ids)s") == 3
    assert client.params.get("project_ids") == ("p1",)
    # unscoped call stays cross-project (backwards compatible)
    client2 = _RecordingClient()
    _reader_with(client2).totals_by_trace_ids(["t1"])
    assert "project_id IN" not in client2.sql


def test_cost_by_trace_ids_prunes_by_project():
    client = _RecordingClient()
    _reader_with(client).cost_by_trace_ids(["t1"], ["p1"])
    assert "FINAL" not in client.sql
    # Newest version of each span first, deleted ones dropped after it.
    assert (
        "FROM spans WHERE trace_id IN %(trace_ids)s "
        "AND project_id IN %(project_ids)s "
        "GROUP BY project_id, trace_id, id" in client.sql
    )
    assert "argMax(tuple(cost, (" in client.sql
    assert "is_deleted), _version) AS newest" in client.sql
    # A NULL cost is unknown, not a zero, and is judged on the newest version.
    assert "= 'unknown' OR cost IS NULL) AND " in client.sql
    assert "if(countIf(newest.2) > 0, NULL, sum(newest.1))" in client.sql
    assert "WHERE newest.3 = 0 GROUP BY trace_id" in client.sql
    assert "is_deleted = 0" not in client.sql
    assert "countIf(" in client.sql
    assert client.params.get("project_ids") == ("p1",)
    client2 = _RecordingClient()
    _reader_with(client2).cost_by_trace_ids(["t1"])
    assert "project_id IN" not in client2.sql


def test_totals_by_trace_ids_batches_large_id_lists():
    class BoundedClient:
        def __init__(self):
            self.batches = []
            self.sqls = []

        def query(self, sql, parameters=None, settings=None):
            tids = parameters["trace_ids"]
            assert len(tids) <= _FEED_TRACE_BATCH_SIZE
            assert parameters["project_ids"] == ("p1",)
            assert "newest.3 = 0" in sql
            self.batches.append(tids)
            self.sqls.append(sql)
            idx = len(self.batches)

            class Result:
                result_rows = [(tids[0], idx * 10, idx * 20, idx * 30)]

            return Result()

    client = BoundedClient()
    unique_ids = [f"trace-{i}" for i in range(2 * _FEED_TRACE_BATCH_SIZE + 1)]
    trace_ids = [*unique_ids, unique_ids[0]]

    result = _reader_with(client).totals_by_trace_ids(trace_ids, ["p1"])

    assert [len(batch) for batch in client.batches] == [
        _FEED_TRACE_BATCH_SIZE,
        _FEED_TRACE_BATCH_SIZE,
        1,
    ]
    seen = [tid for batch in client.batches for tid in batch]
    assert len(seen) == len(unique_ids)
    assert set(seen) == set(unique_ids)
    assert result == {
        client.batches[0][0]: (10, 20, 30),
        client.batches[1][0]: (20, 40, 60),
        client.batches[2][0]: (30, 60, 90),
    }


def test_totals_by_trace_ids_reads_the_root_latency_not_the_sum():
    client = _RecordingClient()
    _reader_with(client).totals_by_trace_ids(["t1"], ["p1"])
    assert "sum(latency_ms)" not in client.sql
    assert "argMax(latency_ms, _version)" in client.sql
    assert "latest_is_deleted = 0 AND latest_parent = ''" in client.sql
    assert "parent_span_id = ''" in client.sql
    assert "sum(prompt_tokens) AS pt" in client.sql


def test_project_root_count_event_window_prunes_on_start_time():
    client = _RecordingClient()
    _reader_with(client).count_with_filters(
        project_id="p1",
        roots_only=True,
        start_time_range=("2026-07-01", "2026-07-02"),
    )

    assert "project_id = %(pid)s" in client.sql
    assert "start_time >= %(str_s)s" in client.sql
    assert "start_time < %(str_e)s" in client.sql
    assert "created_at" not in client.sql
    assert client.params["str_s"] == "2026-07-01"
    assert client.params["str_e"] == "2026-07-02"

    since_client = _RecordingClient()
    _reader_with(since_client).count_with_filters(
        project_id="p1",
        roots_only=True,
        start_time_gte="2026-07-01",
    )
    assert "start_time >= %(stg)s" in since_client.sql
    assert "created_at" not in since_client.sql
    assert since_client.params["stg"] == "2026-07-01"


def test_project_root_count_arrival_window_supports_half_open_end():
    client = _RecordingClient()
    _reader_with(client).count_with_filters(
        project_id="p1",
        roots_only=True,
        created_at_half_open_range=("2026-07-01", "2026-07-02"),
    )

    assert "created_at >= %(chr_s)s" in client.sql
    assert "created_at < %(chr_e)s" in client.sql
    assert "created_at BETWEEN" not in client.sql
    assert client.params["chr_s"] == "2026-07-01"
    assert client.params["chr_e"] == "2026-07-02"


# ── Feed-caller wiring (Lever B delivery) ─────────────────────────────────────
# The reader tests above prove the SQL prunes when a project is passed; these
# prove the feed callers actually PASS it. Without them a revert of the feed.py
# threading (half the fix) leaves the reader tests green while the hot-path reads
# silently go unscoped again. One assertion per caller that owns a project_id.

from unittest.mock import MagicMock, patch  # noqa: E402

from tracer.queries import feed  # noqa: E402


def _reader_cm():
    """(context-manager, reader) pair for patching ``feed.get_reader``."""
    reader = MagicMock()
    cm = MagicMock()
    cm.__enter__.return_value = reader
    cm.__exit__.return_value = False
    return cm, reader


def test_users_affected_in_window_threads_project():
    cm, reader = _reader_cm()
    reader.distinct_end_users_by_trace_ids.return_value = {}
    with patch.object(feed, "get_reader", return_value=cm):
        feed._users_affected_in_window(["t1"], "p1")
    reader.distinct_end_users_by_trace_ids.assert_called_once_with(["t1"], ["p1"])


def test_users_affected_reads_session_members_without_their_start_times():
    """A session member counts the users of every turn. The turns' order does not
    matter to a count, so their root start times are not read."""
    cm, reader = _reader_cm()
    reader.session_trace_ids_map.return_value = {"s1": ["t1", "t2"]}
    reader.distinct_end_users_by_trace_ids.return_value = {
        "t1": {"u1"},
        "t2": {"u1", "u2"},
    }
    with patch.object(feed, "get_reader", return_value=cm):
        counts = feed._fetch_users_affected_batch([(None, "s1", "c1", "p1")])

    assert counts == {"c1": 2}
    reader.session_trace_ids_map.assert_called_once_with("p1", ["s1"])
    reader.per_trace_root_span_start_times.assert_not_called()


def test_project_scope_eval_denominator_preserves_arrival_time_parity():
    """The window stays on arrival time; the start-time floor below it is what
    lets the read skip the partitions of the project's older history."""
    cm, reader = _reader_cm()
    reader.count_with_filters.return_value = 7
    start = datetime(2026, 7, 8, tzinfo=UTC)
    end = datetime(2026, 7, 9, tzinfo=UTC)
    floor = datetime(2026, 7, 1, tzinfo=UTC)

    with patch.object(feed, "get_reader", return_value=cm):
        total = feed._project_scope_total("p1", feed.ClusterSource.EVAL, start, end)

    assert total == 7
    reader.count_with_filters.assert_called_once_with(
        project_id="p1",
        created_at_half_open_range=(start, end),
        start_time_gte=floor,
        roots_only=True,
    )

    reader.count_with_filters.reset_mock()
    with patch.object(feed, "get_reader", return_value=cm):
        total = feed._project_scope_total("p1", feed.ClusterSource.EVAL, start)
    assert total == 7
    reader.count_with_filters.assert_called_once_with(
        project_id="p1",
        created_at_gte=start,
        start_time_gte=floor,
        roots_only=True,
    )


def test_root_input_texts_threads_project():
    # Overview pattern-summary path (_insight_distinctive_topic): the failing and
    # passing corpora both belong to the cluster's project.
    with patch.object(feed, "_get_root_spans_batch", return_value={}) as roots:
        feed._root_input_texts(["t1", "t2"], "p1")
    roots.assert_called_once_with(["t1", "t2"], "p1")
