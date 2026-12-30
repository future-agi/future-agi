"""Project-scoped span reads for the trace-scanner + feed pipelines.

A ``trace_id IN`` read with no ``project_id`` scans every project's spans and can
return another tenant's. These tests pin the project scoping onto the reads that
hold a project_id, so a revert that drops the filter fails loudly here.
"""

from types import SimpleNamespace
from unittest.mock import patch

import pytest

from tracer.queries.feed import _project_cluster_inputs_corpus
from tracer.queries.scan_clustering import get_trace_input_data
from tracer.queries.trace_scanner import fetch_trace_data
from tracer.services.trajectdb.span_reader import TrajectDbSpanReader as CHSpanReader


class _RecordingClient:
    """Captures the SQL + params of the last query; returns no rows."""

    def __init__(self):
        self.sql = None
        self.params = None

    def query(self, sql, params=None, **_options):
        self.sql = sql
        self.params = params or {}
        return SimpleNamespace(rows=[])


def _reader_with(client) -> CHSpanReader:
    return CHSpanReader(client)


class _FakeReaderCM:
    """Context-manager reader that records the project_id it was called with."""

    def __init__(self, sink: dict, method: str):
        self._sink = sink
        self._method = method

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def _record(self, trace_ids, project_id):
        self._sink["trace_ids"] = list(trace_ids)
        self._sink["project_id"] = project_id
        return []

    def list_by_trace_ids(
        self,
        trace_ids,
        *,
        project_id=None,
        include_heavy=True,
        include_simulation_mark=False,
    ):
        assert self._method == "list_by_trace_ids"
        self._sink["include_heavy"] = include_heavy
        self._sink["include_simulation_mark"] = include_simulation_mark
        return self._record(trace_ids, project_id)

    def roots_by_trace_ids(self, trace_ids, *, project_id=None, **_):
        assert self._method == "roots_by_trace_ids"
        return self._record(trace_ids, project_id)


# ─── reader level: the WHERE predicate ────────────────────────────────────────
def test_list_by_trace_ids_adds_project_predicate_when_scoped():
    client = _RecordingClient()
    _reader_with(client).list_by_trace_ids(["t1", "t2"], project_id="proj-9")
    assert "project_id " in client.sql.split("WHERE", 1)[1]
    assert "proj-9" in str(client.params)


def test_list_by_trace_ids_refuses_an_unscoped_read():
    # A trace id can be held by several tenants: no scope, no SQL.
    from tracer.services.trajectdb.span_reader import UnscopedSpanReadError

    client = _RecordingClient()
    with pytest.raises(UnscopedSpanReadError):
        _reader_with(client).list_by_trace_ids(["t1"])
    assert client.sql is None


def test_list_by_trace_ids_project_ids_scope_binds_an_in_predicate():
    client = _RecordingClient()
    _reader_with(client).list_by_trace_ids(["t1"], project_ids=["p1", "p2", "p1"])
    assert "project_id IN " in client.sql
    assert ["p1", "p2"] in [
        list(value) for value in client.params.values() if not isinstance(value, str)
    ]


# ─── reader level: heavy (default) vs lean projection ─────────────────────────
def test_list_by_trace_ids_limits_rows_only_when_asked():
    client = _RecordingClient()
    _reader_with(client).list_by_trace_ids(["t1"], project_id="p")
    assert "LIMIT" not in client.sql
    _reader_with(client).list_by_trace_ids(["t1"], project_id="p", limit=5001)
    # Bound as a parameter, never put into the SQL text.
    assert "LIMIT" in client.sql and "5001" not in client.sql
    assert 5001 in client.params.values()


def test_list_by_trace_ids_caps_child_spans_of_each_trace():
    client = _RecordingClient()
    _reader_with(client).list_by_trace_ids(
        ["t1", "t2"], project_id="p", child_types=["agent", "llm"], limit_per_trace=40
    )
    assert client.sql.rstrip().endswith("BY trace_id")
    assert 40 in client.params.values()
    assert ["agent", "llm"] in [
        list(value)
        for value in client.params.values()
        if not isinstance(value, (str, int))
    ]


# ─── FINAL skip-index safety: setting on, is_deleted predicate off ────────────


# ─── scanner fetch path forwards project_id ───────────────────────────────────
def test_fetch_trace_data_scopes_read_to_project():
    sink: dict = {}
    reader = _FakeReaderCM(sink, "list_by_trace_ids")
    with patch("tracer.services.trajectdb.span_reader.get_reader", return_value=reader):
        result = fetch_trace_data(["t1", "t2"], "proj-42")
    assert sink["project_id"] == "proj-42"  # FAILS if fetch drops the scope
    assert sink["include_heavy"] is False  # scanner reads lean (fat cols stubbed)
    assert sink["include_simulation_mark"] is True
    assert result == []


# ─── the two lean roots swaps (embed step + feed corpus) stay scoped ──────────
# These read only each trace's first root input.value, so they were switched from
# the heavy all-spans list_by_trace_ids to the lean roots_by_trace_ids — the
# second + third instances of the same unprunable read. Pin the scope so a revert
# to the heavy/unscoped read fails here, not as an OOM in prod.
def test_get_trace_input_data_scopes_embed_read():
    sink: dict = {}
    reader = _FakeReaderCM(sink, "roots_by_trace_ids")
    with (
        patch("tracer.queries.scan_clustering.get_reader", return_value=reader),
        patch("tracer.queries.scan_clustering.TraceScanResult") as tsr,
    ):
        # one scanned trace so we reach the reader (CH root input is the sole
        # source post-cutover — no PG Trace.input fallback).
        tsr.objects.filter.return_value.values_list.return_value = [("t-1", True)]
        get_trace_input_data(["t-1"], "proj-embed")
    assert sink["project_id"] == "proj-embed"


def test_project_cluster_inputs_corpus_scopes_read():
    sink: dict = {}
    reader = _FakeReaderCM(sink, "roots_by_trace_ids")
    with (
        patch("tracer.queries.feed.get_reader", return_value=reader),
        patch("tracer.queries.feed._current_memberships") as memberships,
    ):
        memberships.return_value.filter.return_value.values_list.return_value = [
            ("cluster-1", "t-1")
        ]
        _project_cluster_inputs_corpus("proj-corpus")
    assert sink["project_id"] == "proj-corpus"
