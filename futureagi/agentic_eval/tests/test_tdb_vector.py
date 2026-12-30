"""Unit and optional live checks for the TrajectDB vector adapter."""
from __future__ import annotations

import json
import os

import pytest

from agentic_eval.core.database.tdb_vector import TrajectDBVectorDB, _ddl


class FakeResponse:
    status_code = 200
    text = "[]"

    def json(self):
        return []


class FakeSession:
    def __init__(self):
        self.calls = []

    def post(self, url, **kwargs):
        self.calls.append((url, kwargs))
        return FakeResponse()

    def close(self):
        pass


def test_ddl_uses_flattened_columns_and_cleanup_setting():
    ddl = _ddl("feedbacks")
    assert "Nested" not in ddl
    assert "organization_id String" in ddl
    assert "metadata_json String" in ddl
    assert "ReplacingMergeTree(_version, is_deleted)" in ddl
    assert "allow_experimental_replacing_merge_with_cleanup = 1" in ddl


def test_writes_are_json_each_row_and_reads_are_readonly():
    session = FakeSession()
    db = TrajectDBVectorDB(session=session, config={"url": "http://example.test", "database": "default"})
    db.create_table("feedbacks")
    db.upsert_vector(
        "feedbacks",
        "eval",
        [1.0, 0.0],
        {"organization_id": "org", "feedback_id": "fb", "feedback_input": "input", "item_id": "item", "input_type": "text"},
        ["feedback_id", "feedback_input"],
    )
    calls = session.calls
    assert any("CREATE TABLE" in (call[1]["data"].decode() if isinstance(call[1]["data"], bytes) else call[1]["data"]) for call in calls)
    insert = next(call for call in calls if "JSONEachRow" in str(call[1]["params"]))
    row = json.loads(insert[1]["data"].decode().splitlines()[0])
    assert row["organization_id"] == "org"
    assert row["vector"] == [1.0, 0.0]
    assert row["metadata_json"]


def test_read_guard_rejects_mutation():
    db = TrajectDBVectorDB(session=FakeSession(), config={"url": "http://example.test"})
    with pytest.raises(RuntimeError):
        db.execute_read("ALTER TABLE feedbacks DELETE WHERE 1")


@pytest.mark.skipif(not os.getenv("TRAJECTDB_URL"), reason="TRAJECTDB_URL is required for live integration")
def test_live_mixed_dimensions_tenant_tombstone_and_cleanup():
    db = TrajectDBVectorDB()
    db.create_table("feedbacks")
    rows = []
    for dim, feedback_id in ((384, "fb384"), (512, "fb512"), (768, "fb768")):
        rows.append((dim, feedback_id))
        db.upsert_vector(
            "feedbacks", "live-eval", [1.0] + [0.0] * (dim - 1),
            {"organization_id": "tenant-a", "feedback_id": feedback_id, "feedback_input": "q", "item_id": feedback_id, "input_type": "text"},
            ["feedback_id", "feedback_input"],
        )
    assert len(db.vector_similarity_search("feedbacks", [1.0] + [0.0] * 383, {"organization_id": "tenant-a"}, eval_id="live-eval")) == 1
    assert len(db.vector_similarity_search("feedbacks", [1.0] + [0.0] * 511, {"organization_id": "tenant-a"}, eval_id="live-eval")) == 1
    assert not db.vector_similarity_search("feedbacks", [1.0] + [0.0] * 383, {"organization_id": "tenant-b"}, eval_id="live-eval")
    db.mark_deleted_by_metadata("feedbacks", {"feedback_id": "fb384"}, eval_id="live-eval")
    assert not db.vector_similarity_search("feedbacks", [1.0] + [0.0] * 383, {"organization_id": "tenant-a"}, eval_id="live-eval")
    db.optimize("feedbacks")
    db.close()
