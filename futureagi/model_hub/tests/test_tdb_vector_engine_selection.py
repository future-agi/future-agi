"""TrajectDB vector DDL contract tests."""

import pytest

from agentic_eval.core.database.tdb_vector import _ddl


@pytest.mark.parametrize("table", ["feedbacks", "syn"])
def test_a_vector_table_is_a_flat_replacing_merge_tree(table):
    sql = _ddl(table)
    assert "Nested" not in sql
    assert "organization_id String" in sql
    assert "vector Array(Float32)" in sql
    assert "ReplacingMergeTree(_version, is_deleted)" in sql
    assert "ORDER BY (organization_id, " in sql
    assert "allow_experimental_replacing_merge_with_cleanup = 1" in sql


def test_only_the_chunks_have_a_text_index():
    index = "INDEX idx_syn_chunk_text chunk_text TYPE text GRANULARITY 1"
    assert index in _ddl("syn")
    assert "INDEX" not in _ddl("feedbacks")
