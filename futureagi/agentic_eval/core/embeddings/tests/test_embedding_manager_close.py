"""Verify EmbeddingManager.close() closes only its own vector DB client."""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from django.db import connection, transaction

from agentic_eval.core.embeddings.embedding_manager import EmbeddingManager


def _make_manager() -> tuple[EmbeddingManager, MagicMock]:
    manager = EmbeddingManager.__new__(EmbeddingManager)
    db_client = MagicMock()
    manager.db_client = db_client
    manager.input_types = None
    return manager, db_client


def test_close_closes_vector_client_without_closing_django_connections():
    manager, db_client = _make_manager()
    spy_conn = MagicMock()

    with patch("django.db.connections.all", return_value=[spy_conn]):
        manager.close()

    db_client.close.assert_called_once_with()
    spy_conn.close.assert_not_called()


@pytest.mark.django_db
def test_close_inside_atomic_block_keeps_transaction_intact():
    manager, db_client = _make_manager()

    with transaction.atomic():
        manager.close()
        assert connection.in_atomic_block is True
        with connection.cursor() as cursor:
            cursor.execute("SELECT 1")
            assert cursor.fetchone() == (1,)

    db_client.close.assert_called_once_with()


@pytest.mark.django_db
def test_few_shot_retrieval_does_not_drop_django_connection():
    from evaluations.engine.params import _get_few_shot_examples

    manager, db_client = _make_manager()
    manager.retrieve_avg_rag_based_examples = MagicMock(return_value=[])
    eval_template = SimpleNamespace(
        id="tpl-1",
        config={"required_keys": ["input"], "optional_keys": []},
    )

    with (
        patch(
            "agentic_eval.core.embeddings.embedding_manager.EmbeddingManager",
            return_value=manager,
        ),
        patch(
            "agentic_eval.core.embeddings.feedback_image_guard."
            "process_feedback_examples_safely",
            return_value=[{"input": "a", "output": "b"}],
        ),
        transaction.atomic(),
    ):
        result = _get_few_shot_examples(
            eval_template,
            {"input": "hello"},
            organization_id="org-1",
        )
        assert result == [{"input": "a", "output": "b"}]
        assert connection.in_atomic_block is True
        with connection.cursor() as cursor:
            cursor.execute("SELECT 1")
            assert cursor.fetchone() == (1,)

    db_client.close.assert_called_once_with()
