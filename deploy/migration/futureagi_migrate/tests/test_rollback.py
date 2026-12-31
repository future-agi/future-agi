import json

from futureagi_migrate.rollback import export_reverse_delta


class Reader:
    def __init__(self, *rows):
        self.rows = rows

    def rows_after(self, t_cut_ns, table=None):
        return self.rows

    def is_whole(self, t_cut_ns, table):
        return table == "scores"


def test_the_receipt_says_what_was_exported_and_that_nothing_was_restored(tmp_path):
    receipt = export_reverse_delta(
        Reader({"id": "x", "vector": [1.0, 2.0]}), t_cut_ns=10, tables=["spans", "scores"], output_dir=tmp_path,
        deleted=lambda table: [{"id": "y"}] if table == "spans" else [],
    )
    assert receipt.verified and receipt.rows == {"spans": 1, "scores": 1} and receipt.deleted == {"spans": 1, "scores": 0}
    assert receipt.whole_tables == ("scores",)
    assert json.loads((tmp_path / "spans.deleted.jsonl").read_text()) == {"id": "y"} and not (tmp_path / "scores.deleted.jsonl").exists()
    written = json.loads((tmp_path / "rollback_receipt.json").read_text())
    assert written["verified"] and written["legacy_store_written"] is False
    assert set(written["sha256"]) == {"spans.jsonl", "scores.jsonl", "spans.deleted.jsonl"}


def test_a_row_leaves_as_it_is(tmp_path):
    """A sender's attributes named key and value are no legacy metadata."""
    row = {"id": "x", "attributes": {"key": "k", "value": "v", "deep": [{"key": 1}]}, "metadata": "{}", "metadata_json": '{"a":1}', "input": "ünï\n"}
    export_reverse_delta(Reader(row), t_cut_ns=10, tables=["spans"], output_dir=tmp_path)
    assert json.loads((tmp_path / "spans.jsonl").read_text()) == row
