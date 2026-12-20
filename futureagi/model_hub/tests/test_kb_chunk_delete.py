"""``EmbeddingManager.delete_kb_chunks`` drops every chunk of one KB.

The ClickHouse client is faked, so this pins the query's scope: the KB id and
the organization, both bound as parameters, and nothing per file.
"""

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from agentic_eval.core.embeddings.embedding_manager import EmbeddingManager


def _manager(table_exists=True):
    client = MagicMock()
    client.execute.side_effect = lambda query, *args: (
        [[table_exists]] if query.startswith("EXISTS TABLE") else None
    )
    return SimpleNamespace(db_client=SimpleNamespace(client=client)), client


def test_deletes_by_kb_and_organization_only():
    manager, client = _manager()

    EmbeddingManager.delete_kb_chunks(manager, "kb-1", "syn", "org-1")

    query, params = client.execute.call_args_list[-1].args
    assert query.startswith("ALTER TABLE syn DELETE WHERE eval_id = %(kb_id)s")
    assert "%(organization_id)s" in query
    assert "file_id" not in query
    assert params == {"kb_id": "kb-1", "organization_id": "org-1"}


def test_missing_table_is_a_no_op():
    manager, client = _manager(table_exists=False)

    EmbeddingManager.delete_kb_chunks(manager, "kb-1", "syn", "org-1")

    assert client.execute.call_count == 1


def test_delete_errors_propagate():
    manager, client = _manager()
    client.execute.side_effect = [[[True]], RuntimeError("ch down")]

    with pytest.raises(RuntimeError, match="ch down"):
        EmbeddingManager.delete_kb_chunks(manager, "kb-1", "syn", "org-1")
