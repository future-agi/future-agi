"""Unit and live checks for TrajectDB vector-table compaction and KB sampling."""
from __future__ import annotations

import json
import os
import time

import pytest

from model_hub.tasks.optimize_vector_tables import (
    COMPACTED_TABLES,
    VECTOR_TABLES,
    optimize_vector_tables,
)


class FakeClient:
    def __init__(self, failures=()):
        self.calls = []
        self.failures = set(failures)

    def command(self, sql, **kwargs):
        self.calls.append((sql, kwargs))
        table = sql.split()[2]
        if table in self.failures:
            raise RuntimeError(f"boom: {table}")


def test_optimizer_runs_every_table_and_isolates_errors():
    client = FakeClient({"syn"})
    result = optimize_vector_tables(client=client)
    # Not CLEANUP: on TrajectDB 1.14.2 an older write that arrived after it made a
    # deleted vector visible again (test_w5_datasets_evals_vectors_live.py,
    # test_maintenance_never_brings_a_deleted_vector_back).
    assert [call[0] for call in client.calls] == [
        f"OPTIMIZE TABLE {table} FINAL" for table in COMPACTED_TABLES
    ]
    assert set(COMPACTED_TABLES) - set(VECTOR_TABLES) == {
        "fi_observed_attribute_keys",
        "fi_observed_attribute_values",
    }
    assert result["succeeded"] == len(COMPACTED_TABLES) - 1
    assert result["failed"] == 1
    assert result["tables"][3]["ok"] is False


def test_optimizer_rejects_unsafe_names():
    client = FakeClient()
    result = optimize_vector_tables(tables=["good", "bad-name"], client=client)
    assert result["succeeded"] == 1
    assert result["failed"] == 1
    assert client.calls == [("OPTIMIZE TABLE good FINAL", client.calls[0][1])]


def test_consecutive_runs_use_fresh_idempotency_keys():
    client = FakeClient()
    optimize_vector_tables(tables=["syn"], client=client)
    optimize_vector_tables(tables=["syn"], client=client)
    assert len(client.calls) == 2
    assert client.calls[0][0] == client.calls[1][0]
    assert client.calls[0][1]["idempotency_key"] != client.calls[1][1]["idempotency_key"]


@pytest.mark.skipif(not os.getenv("TRAJECTDB_URL"), reason="TRAJECTDB_URL is required for live integration")
def test_live_optimize_and_siphash_sample():
    from agentic_eval.core.database.tdb_vector import TrajectDBVectorDB

    db = TrajectDBVectorDB()
    db.create_table("syn")
    seed = "ws-v3-live-seed"
    rows = []
    for i in range(3):
        rows.append(
            {
                "organization_id": "ws-v3-org",
                "eval_id": "ws-v3-eval",
                "file_id": "ws-v3-file",
                "chunk_id": f"ws-v3-chunk-{i}",
                "id": f"ws-v3-{i}",
                "item_id": f"ws-v3-{i}",
                "source_dataset_id": "",
                "chunk_text": f"chunk {i}",
                "embedding": [1.0] + [0.0] * 383,
                "metadata_json": json.dumps({"chunk_text": f"chunk {i}"}),
                # Newer than the delete that an earlier run of this test left.
                "_version": time.time_ns(),
                "is_deleted": 0,
            }
        )
    db._write_rows("syn", rows)
    try:
        sampled = db.execute_read(
            "SELECT chunk_id FROM syn WHERE eval_id = {eval_id:String} AND is_deleted = 0 "
            "ORDER BY sipHash64(concat(chunk_id, {seed:String})) LIMIT {limit:UInt32}",
            {"eval_id": "ws-v3-eval", "seed": seed, "limit": 3},
        )
        sampled_again = db.execute_read(
            "SELECT chunk_id FROM syn WHERE eval_id = {eval_id:String} AND is_deleted = 0 "
            "ORDER BY sipHash64(concat(chunk_id, {seed:String})) LIMIT {limit:UInt32}",
            {"eval_id": "ws-v3-eval", "seed": seed, "limit": 3},
        )
        assert sampled == sampled_again

        from ee.agenthub.synthetic_data_agent.kb_seed_instruction_agent import KBSeedInstructionAgent
        agent = KBSeedInstructionAgent.__new__(KBSeedInstructionAgent)
        agent.table_name = "syn"
        agent.doc_ids = ["ws-v3-eval"]
        agent.db_client = db
        os.environ["KB_SAMPLE_SEED"] = seed
        try:
            agent_sample = agent._seed_rows(3)
        finally:
            os.environ.pop("KB_SAMPLE_SEED", None)
        assert len(agent_sample) == 3
        os.environ["KB_SAMPLE_SEED"] = seed
        try:
            agent_sample_again = agent._seed_rows(3)
        finally:
            os.environ.pop("KB_SAMPLE_SEED", None)
        assert agent_sample == agent_sample_again
        db.optimize("syn")
    finally:
        db.mark_deleted_by_metadata("syn", {"organization_id": "ws-v3-org"}, eval_id="ws-v3-eval")
        db.optimize("syn")
        db.close()
