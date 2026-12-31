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


def test_a_read_is_read_only_in_its_database_with_its_sql_in_the_body():
    session = Mock()
    response = Mock(status_code=200, text="[]")
    response.json.return_value = []
    session.post.return_value = response
    db = TrajectDBVectorDB(
        session=session, config={"url": "http://example.test", "database": "vectors"}
    )
    assert db.execute_read("SELECT 1 WHERE 1 = {one:Int64}", {"one": 1}) == []
    kwargs = session.post.call_args.kwargs
    assert kwargs["params"] == {"readonly": 2, "param_one": "1"}
    assert kwargs["headers"]["X-ClickHouse-Database"] == "vectors"
    # In the body: a vector literal in the URL is refused as too long.
    assert kwargs["data"] == b"SELECT 1 WHERE 1 = {one:Int64} FORMAT JSONCompact"
