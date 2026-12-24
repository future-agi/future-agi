"""Regression coverage for ``ingest_dataset_rows_to_kb`` (#933 review follow-up).

``KBIndexer`` is mocked at the class boundary — the real indexer talks to S3
and an embedding service, neither available here — so these tests verify the
task's own row selection, per-row concatenation, and worker-pool reuse.
"""

import pytest

from model_hub.models.choices import (
    DatasetSourceChoices,
    DataTypeChoices,
    SourceChoices,
    StatusType,
)
from model_hub.models.develop_dataset import (
    Cell,
    Column,
    Dataset,
    KnowledgeBaseFile,
    Row,
)
from model_hub.tasks import develop_dataset
from model_hub.utils.kb_indexer import (
    KB_EMBEDDINGS_UNAVAILABLE_ERROR,
    KnowledgeBaseIndexingError,
)
from tfc.middleware.workspace_context import clear_workspace_context

MODULE = "model_hub.tasks.develop_dataset"

# The activity wrapper closes the DB connection the test transaction runs on.
ingest_dataset_rows_to_kb = develop_dataset.ingest_dataset_rows_to_kb._original_func


@pytest.fixture(autouse=True)
def _clear_workspace_context():
    """These tests query KnowledgeBaseFile.objects (workspace-scoped) against
    a KB created with no workspace — make sure no earlier test's thread-local
    workspace context is still set."""
    clear_workspace_context()
    yield
    clear_workspace_context()


def _dataset_with_rows(organization, rows):
    """``rows`` is a list of ``{column_name: value}`` dicts, one per row."""
    dataset = Dataset.objects.create(
        name="ingest-source-dataset",
        source=DatasetSourceChoices.BUILD.value,
        organization=organization,
    )
    column_names = list({name for row in rows for name in row})
    columns = {
        name: Column.objects.create(
            name=name,
            data_type=DataTypeChoices.TEXT.value,
            dataset=dataset,
            source=SourceChoices.OTHERS.value,
            status=StatusType.COMPLETED.value,
        )
        for name in column_names
    }
    for order, row_values in enumerate(rows):
        row = Row.objects.create(dataset=dataset, order=order)
        for name, value in row_values.items():
            Cell.objects.create(
                dataset=dataset, column=columns[name], row=row, value=value
            )
    return dataset, columns


@pytest.fixture
def kb(organization):
    return KnowledgeBaseFile.objects.create(
        organization=organization, name="ingest-target-kb"
    )


@pytest.mark.integration
class TestIngestDatasetRowsToKb:
    def test_concatenates_selected_columns_per_row_in_order(
        self, mocker, organization, kb
    ):
        dataset, columns = _dataset_with_rows(
            organization,
            [
                {"title": "Row One Title", "body": "Row one body text."},
                {"title": "Row Two Title", "body": "Row two body text."},
            ],
        )
        indexer = mocker.patch(f"{MODULE}.KBIndexer").return_value

        result = ingest_dataset_rows_to_kb(
            str(dataset.id),
            [str(columns["title"].id), str(columns["body"].id)],
            str(kb.id),
            str(organization.id),
        )

        assert result == {"indexed": 2, "errors": 0}
        texts = [call.args[0] for call in indexer.process_content.call_args_list]
        assert texts == [
            "Row One Title\n\nRow one body text.",
            "Row Two Title\n\nRow two body text.",
        ]
        kb.refresh_from_db()
        assert kb.status == StatusType.COMPLETED.value

    def test_shares_one_executor_across_all_rows(self, mocker, organization, kb):
        dataset, columns = _dataset_with_rows(
            organization,
            [{"body": "first"}, {"body": "second"}, {"body": "third"}],
        )
        indexer = mocker.patch(f"{MODULE}.KBIndexer").return_value

        ingest_dataset_rows_to_kb(
            str(dataset.id),
            [str(columns["body"].id)],
            str(kb.id),
            str(organization.id),
        )

        executors_used = {
            call.kwargs["executor"] for call in indexer.process_content.call_args_list
        }
        assert indexer.process_content.call_count == 3
        assert len(executors_used) == 1

    def test_rows_with_no_selected_column_content_are_skipped(
        self, mocker, organization, kb
    ):
        dataset, columns = _dataset_with_rows(
            organization,
            [{"body": "has content"}, {"body": ""}],
        )
        indexer = mocker.patch(f"{MODULE}.KBIndexer").return_value

        result = ingest_dataset_rows_to_kb(
            str(dataset.id),
            [str(columns["body"].id)],
            str(kb.id),
            str(organization.id),
        )

        assert result == {"indexed": 1, "errors": 0}
        assert indexer.process_content.call_count == 1

    def test_every_row_is_indexed_in_order_across_batches(
        self, mocker, organization, kb
    ):
        mocker.patch(f"{MODULE}.DATASET_KB_ROW_BATCH", 2)
        dataset, columns = _dataset_with_rows(
            organization, [{"body": f"row {i}"} for i in range(5)]
        )
        indexer = mocker.patch(f"{MODULE}.KBIndexer").return_value

        result = ingest_dataset_rows_to_kb(
            str(dataset.id),
            [str(columns["body"].id)],
            str(kb.id),
            str(organization.id),
        )

        assert result == {"indexed": 5, "errors": 0}
        texts = [call.args[0] for call in indexer.process_content.call_args_list]
        assert texts == [f"row {i}" for i in range(5)]

    def test_all_rows_failing_reports_the_indexing_error(
        self, mocker, organization, kb
    ):
        """With model serving down every row fails; the KB has to say so
        instead of claiming the columns were empty."""
        dataset, columns = _dataset_with_rows(organization, [{"body": "a"}])
        indexer = mocker.patch(f"{MODULE}.KBIndexer").return_value
        indexer.process_content.side_effect = KnowledgeBaseIndexingError(
            KB_EMBEDDINGS_UNAVAILABLE_ERROR
        )

        ingest_dataset_rows_to_kb(
            str(dataset.id),
            [str(columns["body"].id)],
            str(kb.id),
            str(organization.id),
        )

        kb.refresh_from_db()
        assert kb.status == StatusType.FAILED.value
        assert KB_EMBEDDINGS_UNAVAILABLE_ERROR in kb.last_error

    def test_some_rows_failing_is_partial(self, mocker, organization, kb):
        dataset, columns = _dataset_with_rows(
            organization, [{"body": "good"}, {"body": "bad"}]
        )
        indexer = mocker.patch(f"{MODULE}.KBIndexer").return_value
        indexer.process_content.side_effect = [None, RuntimeError("boom")]

        result = ingest_dataset_rows_to_kb(
            str(dataset.id),
            [str(columns["body"].id)],
            str(kb.id),
            str(organization.id),
        )

        assert result == {"indexed": 1, "errors": 1}
        kb.refresh_from_db()
        assert kb.status == StatusType.PARTIAL_COMPLETED.value
        assert kb.last_error == "1 row(s) failed to index. boom"

    def test_each_attempt_clears_only_this_datasets_chunks(
        self, mocker, organization, kb
    ):
        """A Temporal retry starts again from the first row. Files can have been
        added to the KB by then, so the clear is by dataset, never KB-wide."""
        dataset, columns = _dataset_with_rows(organization, [{"body": "only"}])
        indexer = mocker.patch(f"{MODULE}.KBIndexer").return_value

        for _attempt in range(2):
            ingest_dataset_rows_to_kb(
                str(dataset.id),
                [str(columns["body"].id)],
                str(kb.id),
                str(organization.id),
            )

        names = [
            name
            for name, _args, _kwargs in indexer.mock_calls
            if name in ("remove_dataset_chunks_from_kb", "process_content")
        ]
        assert names == [
            "remove_dataset_chunks_from_kb",
            "process_content",
            "remove_dataset_chunks_from_kb",
            "process_content",
        ]
        indexer.remove_dataset_chunks_from_kb.assert_called_with(
            str(dataset.id), str(kb.id), str(organization.id)
        )
        indexer.remove_all_chunks_from_kb.assert_not_called()
        # The clear finds chunks by the dataset id they were stored with.
        for call in indexer.process_content.call_args_list:
            assert call.kwargs["source_dataset_id"] == str(dataset.id)

    def test_a_failed_clear_still_indexes_the_rows(self, mocker, organization, kb):
        dataset, columns = _dataset_with_rows(organization, [{"body": "only"}])
        indexer = mocker.patch(f"{MODULE}.KBIndexer").return_value
        indexer.remove_dataset_chunks_from_kb.side_effect = RuntimeError("ch down")

        result = ingest_dataset_rows_to_kb(
            str(dataset.id),
            [str(columns["body"].id)],
            str(kb.id),
            str(organization.id),
        )

        assert result == {"indexed": 1, "errors": 0}
        kb.refresh_from_db()
        assert kb.status == StatusType.COMPLETED.value


@pytest.mark.integration
class TestDeleteDatasetSourcedKb:
    """Deleting a whole KB built from dataset rows must drop its chunks.

    Its chunks are stored under row ids and the KB has no ``Files``, so the
    per-file delete loop never runs; the KB-wide delete has to.
    """

    def test_whole_kb_delete_removes_chunks_with_no_files(
        self, mocker, organization, kb
    ):
        indexer = mocker.patch(f"{MODULE}.KBIndexer").return_value

        develop_dataset.remove_kb_files._original_func(
            None, str(organization.id), [str(kb.id)]
        )

        indexer.remove_all_chunks_from_kb.assert_called_once_with(
            str(kb.id), str(organization.id)
        )

    def test_kb_wide_delete_failure_marks_kb_failed(self, mocker, organization, kb):
        indexer = mocker.patch(f"{MODULE}.KBIndexer").return_value
        indexer.remove_all_chunks_from_kb.side_effect = RuntimeError("ch down")

        develop_dataset.remove_kb_files._original_func(
            None, str(organization.id), [str(kb.id)]
        )

        kb.refresh_from_db()
        assert kb.status == StatusType.FAILED.value
        assert kb.last_error == "ch down"
