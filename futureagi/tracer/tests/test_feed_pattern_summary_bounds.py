"""Bounds tests for Error Feed overview baseline and pattern-summary reads."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

from tracer.models.trace_error_analysis import ClusterSource
from tracer.queries import feed, scan_baseline
from tracer.services.trajectdb.clustering_tables import VECTOR_READ_TIMEOUT_SECONDS


class _FakeClient:
    def __init__(self, responses):
        self._responses = list(responses)
        self.calls: list[tuple[str, dict, float]] = []

    def query(self, sql, params=None, *, timeout_seconds):
        self.calls.append((sql, dict(params or {}), timeout_seconds))
        rows = self._responses.pop(0) if self._responses else []
        return SimpleNamespace(rows=rows)


def _patch_client(monkeypatch, responses):
    client = _FakeClient(responses)
    monkeypatch.setattr(scan_baseline, "get_trajectdb_client", lambda: client)
    monkeypatch.setattr(scan_baseline, "ensure_trace_inputs_table", lambda _c: None)
    return client


def test_find_success_trace_baseline_bounds_overfetch_without_not_in(monkeypatch):
    excluded = [f"fail-{i}" for i in range(7000)]
    rows = [
        ("fail-0", 0.01),
        ("pass-1", 0.05),
        ("fail-42", 0.06),
        ("pass-2", 0.10),
        ("pass-3", 0.15),
    ]
    client = _patch_client(monkeypatch, [rows])

    result = scan_baseline.find_success_trace_baseline(
        [0.1, 0.2], "proj-1", k=120, exclude_trace_ids=excluded
    )

    assert result == [("pass-1", 0.05), ("pass-2", 0.10), ("pass-3", 0.15)]
    assert len(client.calls) == 1
    sql, params, timeout_seconds = client.calls[0]
    assert "NOT IN" not in sql
    assert "LIMIT {limit:UInt32}" in sql
    assert len(sql.encode("utf-8")) < 256 * 1024
    assert params == {"embedding": [0.1, 0.2], "project_id": "proj-1", "limit": 2120}
    assert timeout_seconds == VECTOR_READ_TIMEOUT_SECONDS


def test_find_nearest_success_trace_uses_limit_one_when_exclude_empty(monkeypatch):
    client = _patch_client(monkeypatch, [[("pass-best", 0.02)]])

    nearest = scan_baseline.find_nearest_success_trace([0.5, 0.5], "proj-1")

    assert nearest == ("pass-best", 0.02)
    assert len(client.calls) == 1
    assert client.calls[0][1]["limit"] == 1


def test_find_success_trace_baseline_returns_empty_when_all_rows_excluded(monkeypatch):
    excluded = [f"fail-{i}" for i in range(10)]
    client = _patch_client(monkeypatch, [[("fail-1", 0.01), ("fail-2", 0.02)]])

    result = scan_baseline.find_success_trace_baseline(
        [0.2, 0.3], "proj-1", k=5, exclude_trace_ids=excluded
    )

    assert result == []
    assert len(client.calls) == 1


def test_find_success_trace_baseline_drops_traces_without_a_distance(monkeypatch):
    """TrajectDB has no distance to a zero vector and returns NULL for it."""
    _patch_client(monkeypatch, [[("pass-1", 0.05), ("zero", None)]])

    result = scan_baseline.find_success_trace_baseline([0.2, 0.3], "proj-1", k=5)

    assert result == [("pass-1", 0.05)]


def test_get_cluster_trace_embeddings_chunks_oldest_first_and_stops_on_hit(monkeypatch):
    # 7,000 rows with repeats: 1,500 distinct IDs repeated in order.
    raw_ids = [f"t-{i % 1500:04d}" for i in range(7000)]
    qs = MagicMock()
    qs.order_by.return_value.values_list.return_value = iter(raw_ids)
    monkeypatch.setattr(
        scan_baseline.ErrorClusterTraces.objects, "filter", lambda **_kw: qs
    )
    client = _patch_client(monkeypatch, [[("t-0003", [0.25, 0.75])]])

    hit = scan_baseline.get_cluster_trace_embeddings("cluster-1", "proj-1")

    assert hit == ("t-0003", [0.25, 0.75])
    qs.order_by.assert_called_once_with("created_at", "id")
    assert len(client.calls) == 1
    sql, params, _timeout = client.calls[0]
    assert len(params["trace_ids"]) == 1000
    assert params["trace_ids"][0] == "t-0000"
    assert params["trace_ids"][-1] == "t-0999"
    assert "LIMIT 1\n" in sql


def test_get_cluster_trace_embeddings_caps_probes_on_100k_missing_rows(monkeypatch):
    raw_ids = (f"t-{i:06d}" for i in range(100_000))
    qs = MagicMock()
    qs.order_by.return_value.values_list.return_value = raw_ids
    monkeypatch.setattr(
        scan_baseline.ErrorClusterTraces.objects, "filter", lambda **_kw: qs
    )
    client = _patch_client(monkeypatch, [[], []])

    hit = scan_baseline.get_cluster_trace_embeddings("cluster-big", "proj-1")

    assert hit is None
    assert len(client.calls) == 2
    assert len(client.calls[0][1]["trace_ids"]) == 1000
    assert len(client.calls[1][1]["trace_ids"]) == 1000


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
            return dict.fromkeys(ids_list, "checkout timeout payment gateway error")
        return dict.fromkeys(ids_list, "normal greeting weather forecast reply")

    def fake_totals_batch(ids, _pid):
        ids_list = list(ids)
        if not ids_list[0].startswith("base-"):
            seen_totals_batches.append(ids_list)
            return dict.fromkeys(ids_list, (5000, 1000, 500))
        return dict.fromkeys(ids_list, (500, 100, 50))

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
