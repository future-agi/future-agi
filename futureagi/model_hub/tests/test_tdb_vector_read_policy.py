"""Read and transport policy tests for TrajectDB vectors."""
from unittest.mock import Mock

import pytest

from agentic_eval.core.database.tdb_vector import TrajectDBVectorDB


def test_read_guard_rejects_mutation_before_http():
    session = Mock()
    db = TrajectDBVectorDB(session=session, config={"url": "http://example.test"})
    with pytest.raises(RuntimeError):
        db.execute_read("ALTER TABLE feedbacks DELETE WHERE 1")
    session.post.assert_not_called()


def test_read_request_sets_readonly_and_clickhouse_database():
    session = Mock()
    response = Mock(status_code=200, text="[]")
    response.json.return_value = []
    session.post.return_value = response
    db = TrajectDBVectorDB(session=session, config={"url": "http://example.test", "database": "vectors"})
    assert db.execute_read("SELECT 1") == []
    kwargs = session.post.call_args.kwargs
    assert kwargs["params"]["readonly"] == 2
    assert kwargs["headers"]["X-ClickHouse-Database"] == "vectors"
    assert "FORMAT JSONCompact" in kwargs["params"]["query"]
