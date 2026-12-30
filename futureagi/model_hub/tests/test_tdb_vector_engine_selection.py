"""TrajectDB vector DDL contract tests."""
from agentic_eval.core.database.tdb_vector import _ddl


def test_feedbacks_ddl_is_flattened_replacing_merge_tree():
    sql = _ddl("feedbacks")
    assert "Nested" not in sql
    assert "embedding Array(Float32)" in sql
    assert "embedding_dim UInt32" in sql
    assert "ReplacingMergeTree(_version, is_deleted)" in sql
    assert "allow_experimental_replacing_merge_with_cleanup = 1" in sql


def test_syn_ddl_has_fixed_nullable_vector_and_text_index():
    sql = _ddl("syn")
    assert "embedding Nullable(Vector(384))" in sql
    assert "INDEX idx_syn_chunk_text chunk_text TYPE text GRANULARITY 1" in sql
    assert "organization_id String" in sql
