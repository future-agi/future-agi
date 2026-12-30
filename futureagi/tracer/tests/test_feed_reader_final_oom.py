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

from tracer.services.trajectdb.span_reader import TrajectDbSpanReader as CHSpanReader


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


def test_list_by_session_refuses_an_unscoped_read():
    # A session id can be held by several tenants: no project, no SQL.
    from tracer.services.trajectdb.span_reader import UnscopedSpanReadError

    client = _RecordingClient()
    with pytest.raises(UnscopedSpanReadError):
        _reader_with(client).list_by_session("s1")
    assert client.sql is None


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
