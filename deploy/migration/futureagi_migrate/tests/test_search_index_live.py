"""Live checks for the derived span search index and parallel verification."""

from __future__ import annotations

from futureagi_migrate.tests import test_live_end_to_end_migration as live

stores = live.stores
run = live.run
with_schema = live.with_schema


def _indexed_rows() -> list[dict]:
    return live.rows("SELECT span_id, input_text, output_text, is_root, parent_span_id FROM span_search_index")


def test_backfill_and_catchup_populate_index_and_keep_oversized_on_fallback(stores, run):
    stores.insert("spans", live.span(200, input="x" * (64 * 1024 + 1), output="small"))
    code, result, error = run("backfill")
    assert code == 0, error
    indexed = _indexed_rows()
    assert len(indexed) == result["tables"]["spans"]["rows"]
    assert live.rows("SELECT span_id FROM spans WHERE attributes['payload_encoding'] = 'indexed'")
    oversized = [row for row in indexed if row["span_id"] == f"{200:016x}"][0]
    assert oversized["input_text"] == oversized["output_text"] == ""
    assert live.rows(f"SELECT span_id FROM spans WHERE span_id = '{200:016x}' AND attributes['payload_encoding'] = 'indexed'") == []

    stores.insert("spans", live.span(5, name="changed", _version=1_799_000_000_000_005_000))
    assert run("catchup")[0] == 0
    assert live.rows(f"SELECT span_id FROM span_search_index WHERE span_id = '{5:016x}'")


def test_tombstoned_and_removed_spans_leave_no_search_index_row(stores, run):
    assert run("backfill")[0] == 0
    stores.insert("spans", live.span(201, _version=1_799_000_000_000_000_201))
    assert run("catchup")[0] == 0
    stores.insert("spans", live.span(201, is_deleted=1, _version=1_799_000_000_000_001_201))
    stores.change("DELETE FROM spans WHERE id = ?", f"{1:016x}")
    assert run("catchup")[0] == 0
    assert live.rows(f"SELECT span_id FROM span_search_index WHERE span_id IN ('{1:016x}', '{201:016x}')") == []


def test_bulk_search_index_pending_is_fail_closed_then_loaded(stores, run, tmp_path):
    bulk = tmp_path / "bulk"
    options = ("--trajectdb-binary", str(live.BINARY), "--cutoff-ts", "2027-01-01T00:00:00Z")
    code, result, error = run(*options, "--bulk-out-dir", str(bulk), "bulk")
    assert code == 0, error
    assert result["search_index_pending"] and result["search_index_rows"] == result["spans"]
    code, _, error = run("verify")
    assert code == 3 and "pending" in error
    code, result, error = run("backfill")
    assert code == 0, error
    report = run("report")[1]
    receipt = next(item["payload"] for item in report["receipts"] if item["name"] == "bulk")
    assert receipt["search_index_pending"] is False
    assert len(_indexed_rows()) == result["tables"]["spans"]["rows"]


def test_verify_parallel_matches_single_process_on_pass_and_drift(stores, run):
    assert run("backfill")[0] == 0
    one = run("--processes", "1", "verify")[1]
    four = run("--processes", "4", "verify")[1]
    assert one["status"] == four["status"] == "PASS"
    assert one["levels"] == four["levels"]

    stores.insert("spans", live.span(5, name="drifted", _version=1_799_000_000_000_005_001))
    one = run("--processes", "1", "verify")[1]
    four = run("--processes", "4", "verify")[1]
    assert one["status"] == four["status"] == "DRIFT"
    assert one["levels"] == four["levels"]
