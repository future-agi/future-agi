"""``EmbeddingManager.delete_kb_chunks`` drops every chunk of one KB.

The vector store is faked, so this pins the scope of the delete: the KB id and
the organization, and nothing per file.
"""

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from agentic_eval.core.embeddings.embedding_manager import EmbeddingManager

TABLE_EXISTS = "SELECT count() FROM system.tables WHERE name = {t:String}"


def _manager(tables=1):
    store = MagicMock()
    store.execute_read.return_value = [(tables,)]
    return SimpleNamespace(db_client=store), store


def test_deletes_by_kb_and_organization_only():
    manager, store = _manager()

    EmbeddingManager.delete_kb_chunks(manager, "kb-1", "syn", "org-1")

    store.execute_read.assert_called_once_with(TABLE_EXISTS, params={"t": "syn"})
    store.mark_deleted_by_metadata.assert_called_once_with(
        "syn", {"organization_id": "org-1"}, eval_id="kb-1"
    )


# TrajectDB sends a count as text.
@pytest.mark.parametrize("tables", [0, "0"])
def test_missing_table_is_a_no_op(tables):
    manager, store = _manager(tables=tables)

    EmbeddingManager.delete_kb_chunks(manager, "kb-1", "syn", "org-1")

    store.mark_deleted_by_metadata.assert_not_called()


def test_delete_errors_propagate():
    manager, store = _manager()
    store.mark_deleted_by_metadata.side_effect = RuntimeError("store down")

    with pytest.raises(RuntimeError, match="store down"):
        EmbeddingManager.delete_kb_chunks(manager, "kb-1", "syn", "org-1")
