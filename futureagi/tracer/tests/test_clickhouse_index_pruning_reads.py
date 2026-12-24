"""Regression guards ensuring ClickHouse 25.3 key and bloom-index pruning stay active.

Under ClickHouse 25.3's analyzer:
1. Aliasing ``toString(col) AS col`` in the SELECT list shadows the physical
   column ``col`` in unqualified ``PREWHERE`` / ``WHERE`` clauses of the same
   SELECT block, disabling primary-key and skip-index pruning.
2. Wrapping ``String`` column ``trace_id`` in ``toString(trace_id)`` inside
   ``WHERE`` disables the ``idx_trace_id`` bloom filter skip index.
3. Reading ``spans FINAL`` without ``use_skip_indexes_if_final=1`` (or with a
   redundant ``is_deleted = 0`` predicate alongside that setting) forces a
   full-table merge across all parts.
"""

from __future__ import annotations

import re
from contextlib import nullcontext
from unittest.mock import patch

from tracer.services.clickhouse import (
    attribute_reads,
    cluster_rca_spans,
    span_attribute_lookups,
)
from tracer.services.clickhouse.v2 import trajectory_sql
from tracer.services.clickhouse.v2.span_reader import CHSpanReader
from tracer.services.clickhouse.v2.trajectory_hydration import (
    TrajectoryReadState,
    pinned_read_state,
)
from tracer.views import observe_comment


class _CapturingSpanReaderClient:
    def __init__(self, rows=None):
        self.calls: list[tuple[str, dict, dict]] = []
        self._rows = rows if rows is not None else []

    def query(self, sql, parameters=None, settings=None):
        self.calls.append((sql, parameters or {}, settings or {}))

        class _Result:
            def __init__(self, result_rows):
                self.result_rows = result_rows

        return _Result(self._rows)


def _reader_with(client: _CapturingSpanReaderClient) -> CHSpanReader:
    reader = CHSpanReader.__new__(CHSpanReader)
    reader._client = client
    return reader


def test_root_ids_by_trace_ids_preserves_key_and_final_skip_index_pruning():
    client = _CapturingSpanReaderClient(
        rows=[("span-1", "trace-1", "11111111-1111-4111-8111-111111111111")]
    )
    out = _reader_with(client).root_ids_by_trace_ids(
        ["trace-1"],
        project_ids=["11111111-1111-4111-8111-111111111111"],
    )

    assert out == {"trace-1": ("span-1", "11111111-1111-4111-8111-111111111111")}
    assert len(client.calls) == 1
    sql, _params, settings = client.calls[0]
    assert settings.get("use_skip_indexes_if_final") == 1
    assert "is_deleted = 0" not in sql
    assert "toString(project_id) AS project_id," not in sql
    assert "toString(project_id) AS project_id " not in sql
    assert "toString(trace_id) AS trace_id," not in sql
    assert "toString(trace_id) AS trace_id " not in sql
    assert "trace_id IN %(trace_ids)s" in sql
    assert "project_id IN %(project_ids)s" in sql


def test_trace_session_ids_by_trace_ids_does_not_shadow_trace_id():
    client = _CapturingSpanReaderClient(
        rows=[("trace-1", "22222222-2222-4222-8222-222222222222")]
    )
    out = _reader_with(client).trace_session_ids_by_trace_ids(
        ["trace-1"],
        project_ids=["11111111-1111-4111-8111-111111111111"],
    )

    assert out == {"trace-1": "22222222-2222-4222-8222-222222222222"}
    assert len(client.calls) == 1
    sql, _params, settings = client.calls[0]
    assert settings.get("use_skip_indexes_if_final") == 1
    assert not re.search(r"toString\(\s*trace_id\s*\)\s+AS\s+trace_id\b", sql)
    assert "trace_id IN %(trace_ids)s" in sql


def test_comment_trace_check_uses_the_trace_id_index_under_final(monkeypatch):
    project_id = "11111111-1111-4111-8111-111111111111"
    client = _CapturingSpanReaderClient(rows=[(1,)])
    monkeypatch.setattr(
        "tracer.services.clickhouse.v2.get_reader",
        lambda: nullcontext(_reader_with(client)),
    )

    assert observe_comment._trace_exists(project_id, "trace-1") is True

    assert len(client.calls) == 1
    sql, params, settings = client.calls[0]
    assert settings.get("use_skip_indexes_if_final") == 1
    assert "is_deleted" not in sql
    assert "FROM spans FINAL" in sql
    assert "project_id = %(pid)s AND trace_id = %(tid)s" in sql
    assert params == {"pid": project_id, "tid": "trace-1"}


def test_attribute_reads_candidate_templates_qualify_prewhere_project_id():
    templates = (
        attribute_reads._CANDIDATE_SQL,
        attribute_reads._STRATIFIED_CANDIDATE_SQL,
        attribute_reads._ORDERED_CANDIDATE_SQL,
        attribute_reads._ORDERED_STRATIFIED_CANDIDATE_SQL,
        attribute_reads._TYPED_VALUE_CANDIDATE_SQL,
        attribute_reads._ORDERED_TYPED_VALUE_CANDIDATE_SQL,
    )
    for sql in templates:
        assert "PREWHERE attribute_source.project_id IN %(project_ids)s" in sql
        assert "PREWHERE project_id IN %(project_ids)s" not in sql
        rewritten = attribute_reads.AttributeReadSelector._single_project_scope_sql(
            sql, ("11111111-1111-4111-8111-111111111111",), {}
        )
        assert (
            "PREWHERE attribute_source.project_id = toUUID(%(scope_project_id)s)"
            in rewritten
        )
        assert "attribute_source.attribute_source." not in rewritten


def test_cluster_rca_spans_queries_preserve_trace_id_bloom_index():
    captured: list[str] = []

    def _fake_exec(sql: str, _params: dict, **_kwargs):
        captured.append(sql)
        return []

    assert "toString(trace_id) AS trace_id" not in cluster_rca_spans._SPAN_COLS
    assert "trace_id" in cluster_rca_spans._AGENT_SPAN_KEYS

    pid = "11111111-1111-4111-8111-111111111111"
    tids = ["trace-1", "trace-2"]
    with (
        patch.object(cluster_rca_spans, "_execute_read", side_effect=_fake_exec),
        pinned_read_state(TrajectoryReadState.NOT_READY),
    ):
        cluster_rca_spans.list_spans_in_traces(pid, tids)
        cluster_rca_spans.search_spans_in_traces(pid, tids, "timeout")
        cluster_rca_spans.aggregate_span_field(pid, tids, "span_status")
        cluster_rca_spans.trace_roots(pid, tids)
        cluster_rca_spans.aggregate_trace_field(pid, tids, "version")
        cluster_rca_spans.timeline_trace_counts(pid, tids)
        cluster_rca_spans.search_trace_ids(pid, tids, "timeout")
        cluster_rca_spans.distinct_sessions(pid, tids)
        cluster_rca_spans.error_messages_in_traces(pid, tids)

    with (
        patch.object(cluster_rca_spans, "_execute_read", side_effect=_fake_exec),
        pinned_read_state(TrajectoryReadState.READY),
    ):
        cluster_rca_spans.trace_roots(pid, tids)

    assert len(captured) == 11
    for sql in captured:
        assert "toString(trace_id) IN" not in sql
        assert not re.search(r"toString\(\s*trace_id\s*\)\s+AS\s+trace_id\b", sql)
        assert "trace_id IN %(tids)s" in sql
    # Ensure ORDER BY on _SPAN_COLS queries resolves the real DateTime64 column,
    # not the toString() alias: the list page's from the newest-version derived
    # table, the search page's (the dev scan) from spans.
    assert "ORDER BY trace_id, latest_spans.start_time" in captured[0]
    assert "ORDER BY trace_id, spans.start_time" in captured[2]


def test_cluster_rca_logical_reads_preserve_trace_id_bloom_index():
    """Store on, in a scope with items: both searches take the logical path.
    The outer rows, the row scope in the failure markers and the rebuild's
    span reads all filter the bare ``trace_id`` against the trace-set CTE,
    never ``toString(trace_id)``. The span list and the roots read have no
    logical form and keep ``trace_id IN %(tids)s``."""
    captured: list[str] = []

    def _fake_exec(sql: str, _params: dict, **_kwargs):
        captured.append(sql)
        return []

    pid = "11111111-1111-4111-8111-111111111111"
    tids = ["trace-1", "trace-2"]
    with (
        patch.object(cluster_rca_spans, "_execute_read", side_effect=_fake_exec),
        patch.object(
            cluster_rca_spans, "_execute_read_raising", side_effect=_fake_exec
        ),
        pinned_read_state(TrajectoryReadState.READY),
        trajectory_sql.pinned_compacted_scope(True),
    ):
        cluster_rca_spans.list_spans_in_traces(pid, tids)
        cluster_rca_spans.search_spans_in_traces(pid, tids, "timeout")
        cluster_rca_spans.search_trace_ids(pid, tids, "timeout")
        cluster_rca_spans.trace_roots(pid, tids)

    # Page and total, logical span search, logical trace-id search, roots;
    # no row comes back, so no count and no items fetch.
    assert len(captured) == 5
    list_page, list_total, span_search, trace_search, roots = captured

    scope = "trace_id IN (SELECT rca_trace_id FROM rca_traces)"
    assert cluster_rca_spans._RCA_TRACE_SCOPE == scope
    for sql in captured:
        assert not re.search(r"toString\(\s*trace_id\s*\)\s*(=|IN\b)", sql)
        assert not re.search(r"toString\(\s*trace_id\s*\)\s+AS\s+trace_id\b", sql)
    # The trace-id search returns the id as text in its projection (no
    # alias, so nothing is shadowed); no predicate wraps the column.
    projection = "SELECT DISTINCT toString(trace_id)"
    assert projection in trace_search
    assert "toString(trace_id)" not in span_search
    # The span page orders by the start_time column, not the toString() alias.
    assert "ORDER BY trace_id, rca_rows.start_time" in span_search
    assert "toString(trace_id)" not in trace_search.replace(projection, "", 1)
    for sql in (span_search, trace_search):
        assert sql.startswith(cluster_rca_spans._RCA_TRACE_SCOPE_CTE)
        assert "trajectory_items" in sql
        assert "trace_id IN %(tids)s" not in sql
        # Outer rows filter on the trace scope in PREWHERE.
        assert f"PREWHERE project_id = %(pid)s AND {scope}" in sql
        # Row scope ANDed into the failure markers.
        assert f"AND ({cluster_rca_spans._RCA_ROW_SCOPE})" in sql
        # The rebuild's span reads.
        assert f"AND ({scope})" in sql
        # Every use of the trace set is the bare form.
        uses = sql.count("(SELECT rca_trace_id FROM rca_traces)")
        assert uses > 1
        assert sql.count(scope) == uses
    for sql in (list_page, list_total, roots):
        assert "trace_id IN %(tids)s" in sql
        assert "rca_traces" not in sql
    assert "payload_envelope" in list_page
    assert "ORDER BY trace_id, latest_spans.start_time" in list_page


def test_span_attribute_lookups_preserve_trace_id_bloom_index():
    captured: list[str] = []

    class _FakeCHClient:
        def execute_read(self, sql, params, **_kwargs):
            captured.append(sql)
            return [], [], 1.0

    pid = "11111111-1111-4111-8111-111111111111"
    with (
        patch.object(
            span_attribute_lookups, "is_clickhouse_enabled", return_value=True
        ),
        patch.object(
            span_attribute_lookups, "ClickHouseClient", return_value=_FakeCHClient()
        ),
    ):
        span_attribute_lookups.list_attributes_for_trace(pid, "trace-1")
        span_attribute_lookups.list_attribute_keys_for_traces(
            pid, ["trace-1", "trace-2"]
        )
        span_attribute_lookups.scoped_trace_ids(
            pid,
            ["trace-1"],
            [
                {
                    "column_id": "status",
                    "filter_config": {
                        "col_type": "string",
                        "filter_type": "exact",
                        "filter_op": "eq",
                        "filter_value": "ERROR",
                    },
                }
            ],
        )
        span_attribute_lookups.aggregate_attribute_over_traces(
            pid, ["trace-1", "trace-2"], "gen_ai.system"
        )

    assert len(captured) == 4
    for sql in captured:
        assert not re.search(r"toString\(\s*trace_id\s*\)\s*(=|IN\b)", sql)
        assert not re.search(r"toString\(\s*trace_id\s*\)\s+AS\s+trace_id\b", sql)
    assert "AND trace_id = %(trace_id)s" in captured[0]
    assert "AND trace_id IN %(tids)s" in captured[1]
    assert "AND trace_id IN %(_tids)s" in captured[2]
    assert "AND trace_id IN %(trace_ids)s" in captured[3]
