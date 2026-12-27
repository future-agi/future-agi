"""Bounds tests for Error Feed overview baseline and pattern-summary reads."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

from tracer.models.trace_error_analysis import ClusterSource
from tracer.queries import feed, scan_baseline


class _FakeVectorDB:
    def __init__(self, responses):
        self._responses = list(responses)
        self.calls: list[tuple[str, dict, int | None]] = []
        self.closed = False

    def execute_read(self, sql, params=None, *, max_result_rows=None):
        self.calls.append((sql, dict(params or {}), max_result_rows))
        if self._responses:
            return self._responses.pop(0)
        return []

    def close(self):
        self.closed = True


def _patch_vector_db(monkeypatch, responses):
    db = _FakeVectorDB(responses)
    monkeypatch.setattr(scan_baseline, "ClickHouseVectorDB", lambda: db)
    monkeypatch.setattr(scan_baseline, "ensure_trace_inputs_table", lambda _db: None)
    return db


def test_find_success_trace_baseline_bounds_overfetch_without_not_in(monkeypatch):
    excluded = [f"fail-{i}" for i in range(7000)]
    rows = [
        ("fail-0", 0.01),
        ("pass-1", 0.05),
        ("fail-42", 0.06),
        ("pass-2", 0.10),
        ("pass-3", 0.15),
    ]
    db = _patch_vector_db(monkeypatch, [rows])

    result = scan_baseline.find_success_trace_baseline(
        [0.1, 0.2], "proj-1", k=120, exclude_trace_ids=excluded
    )

    assert result == [("pass-1", 0.05), ("pass-2", 0.10), ("pass-3", 0.15)]
    assert len(db.calls) == 1
    sql, params, max_rows = db.calls[0]
    assert "NOT IN" not in sql
    assert "LIMIT 1 BY trace_id" in sql
    assert "LIMIT 2120" in sql
    assert len(sql.encode("utf-8")) < 256 * 1024
    assert params == {"project_id": "proj-1"}
    assert max_rows == 2120
    assert db.closed


def test_find_nearest_success_trace_uses_limit_one_when_exclude_empty(monkeypatch):
    db = _patch_vector_db(monkeypatch, [[("pass-best", 0.02)]])

    nearest = scan_baseline.find_nearest_success_trace([0.5, 0.5], "proj-1")

    assert nearest == ("pass-best", 0.02)
    assert len(db.calls) == 1
    sql, _params, max_rows = db.calls[0]
    assert "LIMIT 1 BY trace_id" in sql
    assert "LIMIT 1\n" in sql
    assert max_rows == 1
    assert db.closed


def test_find_success_trace_baseline_returns_empty_when_all_rows_excluded(monkeypatch):
    excluded = [f"fail-{i}" for i in range(10)]
    db = _patch_vector_db(monkeypatch, [[("fail-1", 0.01), ("fail-2", 0.02)]])

    result = scan_baseline.find_success_trace_baseline(
        [0.2, 0.3], "proj-1", k=5, exclude_trace_ids=excluded
    )

    assert result == []
    assert len(db.calls) == 1
    assert db.closed


def test_get_cluster_trace_embeddings_chunks_oldest_first_and_stops_on_hit(monkeypatch):
    # 7,000 rows with repeats: 1,500 distinct IDs repeated in order.
    raw_ids = [f"t-{i % 1500:04d}" for i in range(7000)]
    qs = MagicMock()
    qs.order_by.return_value.values_list.return_value = iter(raw_ids)
    monkeypatch.setattr(
        scan_baseline.ErrorClusterTraces.objects, "filter", lambda **_kw: qs
    )
    db = _patch_vector_db(monkeypatch, [[("t-0003", [0.25, 0.75])]])

    hit = scan_baseline.get_cluster_trace_embeddings("cluster-1", "proj-1")

    assert hit == ("t-0003", [0.25, 0.75])
    qs.order_by.assert_called_once_with("created_at", "id")
    assert len(db.calls) == 1
    _sql, params, max_rows = db.calls[0]
    assert len(params["trace_ids"]) == 1000
    assert params["trace_ids"][0] == "t-0000"
    assert params["trace_ids"][-1] == "t-0999"
    assert max_rows == 1
    assert db.closed


def test_get_cluster_trace_embeddings_caps_probes_on_100k_missing_rows(monkeypatch):
    raw_ids = (f"t-{i:06d}" for i in range(100_000))
    qs = MagicMock()
    qs.order_by.return_value.values_list.return_value = raw_ids
    monkeypatch.setattr(
        scan_baseline.ErrorClusterTraces.objects, "filter", lambda **_kw: qs
    )
    db = _patch_vector_db(monkeypatch, [[], []])

    hit = scan_baseline.get_cluster_trace_embeddings("cluster-big", "proj-1")

    assert hit is None
    assert len(db.calls) == 2
    assert len(db.calls[0][1]["trace_ids"]) == 1000
    assert len(db.calls[1][1]["trace_ids"]) == 1000
    assert db.closed


def test_fetch_pattern_summary_bounds_and_deterministically_samples_large_cluster(
    monkeypatch,
):
    distinct_ids = [f"trace-{i:04d}" for i in range(1500)]
    duplicated_ids = distinct_ids + distinct_ids  # 3,000 rows, 1,500 distinct
    cluster = SimpleNamespace(
        cluster_id="cluster-large",
        project_id="proj-1",
        source=ClusterSource.SCANNER,
    )
    cluster_qs = MagicMock()
    cluster_qs.filter.return_value = cluster_qs
    cluster_qs.first.return_value = cluster

    seen_baseline_exclude: list[list[str]] = []
    seen_root_text_batches: list[list[str]] = []
    seen_totals_batches: list[list[str]] = []

    monkeypatch.setattr(feed, "_cluster_qs_for_access", lambda _cid: cluster_qs)
    monkeypatch.setattr(
        feed, "_trace_ids_for_cluster", lambda _cid, _pid: duplicated_ids
    )

    def fake_baseline(_cid, _pid, exclude, k=120):
        seen_baseline_exclude.append(list(exclude))
        return [f"base-{i}" for i in range(10)]

    def fake_root_texts(ids, _pid):
        ids_list = list(ids)
        if not ids_list[0].startswith("base-"):
            seen_root_text_batches.append(ids_list)
            return {tid: "checkout timeout payment gateway error" for tid in ids_list}
        return {tid: "normal greeting weather forecast reply" for tid in ids_list}

    def fake_totals_batch(ids, _pid):
        ids_list = list(ids)
        if not ids_list[0].startswith("base-"):
            seen_totals_batches.append(ids_list)
            return {tid: (5000, 1000, 500) for tid in ids_list}
        return {tid: (500, 100, 50) for tid in ids_list}

    monkeypatch.setattr(feed, "_passing_baseline_trace_ids", fake_baseline)
    monkeypatch.setattr(feed, "_root_input_texts", fake_root_texts)
    monkeypatch.setattr(feed, "_get_trace_totals_batch", fake_totals_batch)
    monkeypatch.setattr(feed, "_insight_missing_tool", lambda *_a, **_kw: None)
    monkeypatch.setattr(feed, "_insight_brief_phrase", lambda *_a, **_kw: None)
    monkeypatch.setattr(feed, "_scanner_key_moments", lambda *_a, **_kw: [])

    first = feed._fetch_pattern_summary("cluster-large", "proj-1")
    second = feed._fetch_pattern_summary("cluster-large", "proj-1")

    assert len(seen_baseline_exclude[0]) == 1500
    assert len(seen_root_text_batches[0]) == 1000
    assert len(set(seen_root_text_batches[0])) == 1000
    assert len(seen_totals_batches[0]) == 1000
    # Deterministic across repeated calls for the same cluster_id.
    assert seen_root_text_batches[0] == seen_root_text_batches[1]
    assert seen_totals_batches[0] == seen_totals_batches[1]

    by_title = {ins.title: ins for ins in first.insights}
    expected_failing = "1000 sampled of 1500 traces"
    assert "Shared input topic" in by_title
    assert by_title["Shared input topic"].evidence["failing"] == expected_failing
    assert "Latency shift" in by_title
    assert by_title["Latency shift"].evidence["failing"] == expected_failing
    assert [i.title for i in first.insights] == [i.title for i in second.insights]
