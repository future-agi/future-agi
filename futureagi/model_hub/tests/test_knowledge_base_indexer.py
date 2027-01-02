"""Unit coverage for ``KBIndexer`` — the knowledge-base ingestion engine.

``model_hub/utils/kb_indexer.py`` is 456 lines of document parsing, text
cleaning, chunking, embedding dispatch and vector search, live in three call
sites in ``model_hub/tasks/develop_dataset.py`` plus the ee agenthub. It had no
tests: ``test_kb_helpers.py`` covers the scheduling/cancellation orchestration
*around* it, never the indexer itself.

Both external boundaries are mocked, so nothing here reaches the embedding
service or object storage:
  * ``EmbeddingManager``  — embedding + vector-store calls
  * ``get_storage_client`` — MinIO/S3
"""

import os
import tempfile

import pytest

from agentic_eval.core.database.ch_vector import ANY_DISTANCE, ClickHouseVectorDB
from agentic_eval.core.embeddings.embedding_manager import EmbeddingManager
from agentic_eval.core.embeddings.serving_client import SERVING_START_HINT
from model_hub.utils.kb_indexer import (
    KB_EMBEDDINGS_UNAVAILABLE_ERROR,
    KB_INDEX_COL_NAME,
    KB_SEARCH_DEFAULT_RESULTS,
    KB_SEARCH_MAX_RESULTS,
    KB_SOURCE_DATASET_KEY,
    KB_TABLE_NAME,
    Chunk,
    KBIndexer,
    KnowledgeBaseIndexingError,
)

MODULE = "model_hub.utils.kb_indexer"
# kb_indexer imports the PDF reader inside load_pdf() to keep pypdf off the
# startup path, so patch it where that import resolves it.
PDF_READER = "pypdf.PdfReader"


@pytest.fixture
def indexer(mocker):
    """A ``KBIndexer`` with both external boundaries replaced by mocks."""
    embedding_manager = mocker.MagicMock()
    embedding_manager.text_embeddings_available.return_value = True
    # One stored vector per chunk, as the real embedding manager returns.
    embedding_manager.parallel_process_metadata.side_effect = (
        lambda metadatas, **kwargs: [f"id-{i}" for i in range(len(metadatas))]
    )
    mocker.patch(f"{MODULE}.EmbeddingManager", return_value=embedding_manager)
    storage = mocker.MagicMock()
    mocker.patch(f"{MODULE}.get_storage_client", return_value=storage)

    kb_indexer = KBIndexer()
    kb_indexer._test_embedding_manager = embedding_manager
    kb_indexer._test_storage = storage
    return kb_indexer


def _write(tmp_path, name, content, mode="w", **kwargs):
    path = tmp_path / name
    if mode == "w":
        path.write_text(content, **kwargs)
    else:
        path.write_bytes(content)
    return str(path)


class TestCleanText:
    """``_clean_text`` is pure — no mocking needed."""

    def test_empty_input_returns_empty_string(self, indexer):
        assert indexer._clean_text("") == ""
        assert indexer._clean_text(None) == ""

    def test_null_bytes_are_stripped(self, indexer):
        assert "\x00" not in indexer._clean_text("he\x00llo")
        assert indexer._clean_text("he\x00llo") == "hello"

    def test_whitespace_is_normalised_and_trimmed(self, indexer):
        assert indexer._clean_text("  a \n\n b\t\tc  ") == "a b c"

    def test_cid_artifacts_are_removed(self, indexer):
        assert indexer._clean_text("start(cid:123)end") == "startend"

    def test_ordinary_text_is_preserved(self, indexer):
        assert indexer._clean_text("Chapter 1. The beginning.") == (
            "Chapter 1. The beginning."
        )


class TestFileReaders:
    """The per-extension readers, exercised against real temp files."""

    def test_process_text_returns_file_contents(self, indexer, tmp_path):
        path = _write(tmp_path, "doc.txt", "hello knowledge base")

        assert indexer.process_text(path) == "hello knowledge base"

    def test_process_text_returns_none_for_empty_file(self, indexer, tmp_path):
        path = _write(tmp_path, "empty.txt", "")

        assert indexer.process_text(path) is None

    def test_process_docx_joins_paragraphs(self, indexer, tmp_path):
        import docx as docx_module

        document = docx_module.Document()
        document.add_paragraph("first para")
        document.add_paragraph("second para")
        path = str(tmp_path / "doc.docx")
        document.save(path)

        text = indexer.process_docx(path)

        assert "first para" in text
        assert "second para" in text

    def test_process_rtf_extracts_plain_text(self, indexer, tmp_path):
        path = _write(tmp_path, "doc.rtf", r"{\rtf1\ansi hello from rtf\par}")

        assert "hello from rtf" in indexer.process_rtf(path)

    def test_process_pdf_cleans_extracted_pages(self, indexer, mocker):
        page_one = mocker.MagicMock()
        page_one.extract_text.return_value = "page  one\x00"
        page_two = mocker.MagicMock()
        page_two.extract_text.return_value = "page two(cid:7)"
        mocker.patch(
            PDF_READER,
            return_value=mocker.MagicMock(pages=[page_one, page_two]),
        )

        text = indexer.process_pdf("/tmp/whatever.pdf")

        assert text == "page one page two"

    def test_process_pdf_propagates_loader_failure(self, indexer, mocker):
        mocker.patch(PDF_READER, side_effect=RuntimeError("corrupt"))

        with pytest.raises(RuntimeError):
            indexer.process_pdf("/tmp/broken.pdf")


class TestProcessFileDispatch:
    """``process_file`` routes on the file extension."""

    @pytest.mark.parametrize(
        "filename,reader",
        [
            ("doc.pdf", "process_pdf"),
            ("doc.txt", "process_text"),
            ("doc.docx", "process_docx"),
            ("doc.rtf", "process_rtf"),
        ],
    )
    def test_extension_selects_the_matching_reader(
        self, mocker, indexer, filename, reader
    ):
        mocker.patch.object(indexer, reader, return_value="extracted text")
        process_content = mocker.patch.object(indexer, "process_content")

        indexer.process_file(f"/tmp/{filename}", "file-1", "kb-1", "org-1")

        process_content.assert_called_once_with(
            "extracted text", "file-1", "kb-1", "org-1"
        )

    def test_empty_extraction_raises_value_error(self, mocker, indexer):
        mocker.patch.object(indexer, "process_text", return_value=None)
        process_content = mocker.patch.object(indexer, "process_content")

        with pytest.raises(ValueError, match="No content extracted"):
            indexer.process_file("/tmp/doc.txt", "file-1", "kb-1", "org-1")

        process_content.assert_not_called()

    @pytest.mark.parametrize("filename", ["doc.csv", "doc.xlsx", "doc"])
    def test_unsupported_extension_fails_rather_than_silently_passing(
        self, mocker, indexer, filename
    ):
        """An unroutable extension fails loudly with ValueError rather than indexing nothing."""
        process_content = mocker.patch.object(indexer, "process_content")

        with pytest.raises(ValueError, match="Unsupported file format"):
            indexer.process_file(f"/tmp/{filename}", "file-1", "kb-1", "org-1")

        process_content.assert_not_called()

    def test_uppercase_pdf_extension_dispatches_to_process_pdf(self, mocker, indexer):
        process_pdf = mocker.patch.object(
            indexer, "process_pdf", return_value="extracted pdf"
        )
        process_content = mocker.patch.object(indexer, "process_content")

        indexer.process_file("/tmp/doc.PDF", "file-1", "kb-1", "org-1")

        process_pdf.assert_called_once_with("/tmp/doc.PDF")
        process_content.assert_called_once_with(
            "extracted pdf", "file-1", "kb-1", "org-1"
        )


class TestProcessContent:
    """Chunking and the batched embedding dispatch."""

    def test_chunks_are_built_with_stable_ids_and_metadata(self, indexer):
        indexer.process_content("word " * 500, "file-1", "kb-1", "org-1")

        assert indexer.chunks
        first = indexer.chunks[0]
        assert isinstance(first, Chunk)
        assert first.file_id == "file-1"
        assert first.organization_id == "org-1"
        assert first.chunk_id.startswith("file-1_")
        assert first.metadata["chunk_type"] == "semantic"

    def test_embedding_manager_receives_kb_id_and_table(self, indexer):
        indexer.process_content("word " * 500, "file-1", "kb-1", "org-1")

        call = indexer._test_embedding_manager.parallel_process_metadata.call_args
        assert call.kwargs["eval_id"] == "kb-1"
        assert call.kwargs["table_name"] == KB_TABLE_NAME
        assert call.kwargs["inputs_formater"] == [KB_INDEX_COL_NAME]
        assert all(
            KB_INDEX_COL_NAME in metadata for metadata in call.kwargs["metadatas"]
        )

    def test_short_text_produces_a_single_batch(self, indexer):
        indexer.process_content("a short document", "file-1", "kb-1", "org-1")

        assert indexer._test_embedding_manager.parallel_process_metadata.call_count == 1
        assert len(indexer.chunks) == 1

    def test_batch_failure_is_raised_not_swallowed(self, indexer):
        indexer._test_embedding_manager.parallel_process_metadata.side_effect = (
            RuntimeError("vector store down")
        )

        with pytest.raises(RuntimeError, match="Errors occurred during batch"):
            indexer.process_content("word " * 500, "file-1", "kb-1", "org-1")

        assert indexer.chunks == []

    def test_chunks_accumulate_across_calls(self, indexer):
        indexer.process_content("first document", "file-1", "kb-1", "org-1")
        indexer.process_content("second document", "file-2", "kb-1", "org-1")

        file_ids = {chunk.file_id for chunk in indexer.chunks}
        assert file_ids == {"file-1", "file-2"}

    def test_item_ids_repeat_for_the_same_dataset_row_only(self, indexer):
        """The upsert replaces chunks by item id, across knowledge bases."""
        embed = indexer._test_embedding_manager.parallel_process_metadata

        def item_ids(row_id, kb_id):
            indexer.process_content(
                "word " * 500, row_id, kb_id, "org-1", source_dataset_id="ds-1"
            )
            return [m["item_id"] for m in embed.call_args.kwargs["metadatas"]]

        first = item_ids("row-1", "kb-1")

        assert len(first) > 1
        assert len(set(first)) == len(first)
        assert item_ids("row-1", "kb-1") == first
        assert set(first).isdisjoint(item_ids("row-1", "kb-2"))
        assert set(first).isdisjoint(item_ids("row-2", "kb-1"))

    def test_only_dataset_rows_carry_the_dataset_and_item_ids(self, indexer):
        embed = indexer._test_embedding_manager.parallel_process_metadata

        indexer.process_content(
            "row text", "row-1", "kb-1", "org-1", source_dataset_id="ds-1"
        )
        (row_metadata,) = embed.call_args.kwargs["metadatas"]
        indexer.process_content("file text", "file-1", "kb-1", "org-1")
        (file_metadata,) = embed.call_args.kwargs["metadatas"]

        assert row_metadata[KB_SOURCE_DATASET_KEY] == "ds-1"
        assert file_metadata.keys() == {
            "file_id",
            "chunk_id",
            KB_INDEX_COL_NAME,
            "organization_id",
        }


class TestEmbeddingFailuresFailTheFile:
    """A file whose chunks were not embedded must not be reported as indexed.

    ``EmbeddingManager.data_formatter`` logs and swallows embedding errors and
    ``parallel_process_metadata`` skips those rows, so without these checks a
    knowledge base built while model serving is down showed "Completed" with
    nothing stored.
    """

    def test_serving_down_fails_before_embedding_with_actionable_reason(self, indexer):
        indexer._test_embedding_manager.text_embeddings_available.return_value = False

        with pytest.raises(KnowledgeBaseIndexingError) as exc_info:
            indexer.process_content("word " * 500, "file-1", "kb-1", "org-1")

        assert str(exc_info.value) == KB_EMBEDDINGS_UNAVAILABLE_ERROR
        # The same per-setup way to turn serving on as every other feature
        # that needs it (test_serving_optional pins what it says).
        assert SERVING_START_HINT in str(exc_info.value)
        indexer._test_embedding_manager.parallel_process_metadata.assert_not_called()
        assert indexer.chunks == []

    def test_silently_skipped_chunks_fail_the_file(self, indexer):
        indexer._test_embedding_manager.parallel_process_metadata.side_effect = (
            lambda metadatas, **kwargs: []
        )

        with pytest.raises(KnowledgeBaseIndexingError, match="could not be embedded"):
            indexer.process_content("word " * 500, "file-1", "kb-1", "org-1")

        assert indexer.chunks == []

    def test_partially_embedded_file_reports_the_shortfall(self, indexer):
        indexer._test_embedding_manager.parallel_process_metadata.side_effect = (
            lambda metadatas, **kwargs: ["only-one"]
        )

        with pytest.raises(KnowledgeBaseIndexingError) as exc_info:
            indexer.process_content("word " * 500, "file-1", "kb-1", "org-1")

        total = len(
            indexer._test_embedding_manager.parallel_process_metadata.call_args.kwargs[
                "metadatas"
            ]
        )
        assert str(exc_info.value).startswith(f"{total - 1} of {total} chunks")

    def test_serving_lost_mid_file_reports_serving(self, indexer):
        manager = indexer._test_embedding_manager
        manager.parallel_process_metadata.side_effect = lambda metadatas, **kwargs: []
        manager.text_embeddings_available.side_effect = [True, False]

        with pytest.raises(KnowledgeBaseIndexingError) as exc_info:
            indexer.process_content("word " * 500, "file-1", "kb-1", "org-1")

        assert str(exc_info.value) == KB_EMBEDDINGS_UNAVAILABLE_ERROR

    def test_process_s3_file_reports_the_reason_as_the_file_error(
        self, mocker, indexer, tmp_path
    ):
        indexer._test_embedding_manager.text_embeddings_available.return_value = False
        local = _write(tmp_path, "file-1.txt", "some knowledge")
        mocker.patch.object(indexer, "download_s3_file", return_value=local)

        result = indexer.process_s3_file("docs/f.txt", "file-1", "kb-1", "org-1")

        assert result == {
            "file_id": "file-1",
            "kb_id": "kb-1",
            "error": KB_EMBEDDINGS_UNAVAILABLE_ERROR,
        }


class TestS3Download:
    def test_object_key_is_scoped_to_the_knowledge_base(self, indexer, tmp_path):
        local = indexer.download_s3_file(
            "prefix", "org-1", "kb-1", "file-1", str(tmp_path), "pdf"
        )

        indexer._test_storage.fget_object.assert_called_once()
        bucket, object_key, local_path = indexer._test_storage.fget_object.call_args[0]
        assert object_key == "knowledge-base/kb-1/file-1.pdf"
        assert local_path == os.path.join(str(tmp_path), "file-1.pdf")
        assert local == local_path

    def test_download_failure_propagates(self, indexer, tmp_path):
        indexer._test_storage.fget_object.side_effect = OSError("no such key")

        with pytest.raises(OSError):
            indexer.download_s3_file(
                "prefix", "org-1", "kb-1", "file-1", str(tmp_path), "pdf"
            )


class TestProcessS3File:
    def test_success_returns_file_and_kb_ids(self, mocker, indexer):
        mocker.patch.object(indexer, "download_s3_file", return_value="/tmp/f.txt")
        mocker.patch.object(indexer, "process_file")

        result = indexer.process_s3_file("docs/f.txt", "file-1", "kb-1", "org-1")

        assert result == {"file_id": "file-1", "kb_id": "kb-1"}

    def test_extension_is_taken_from_the_source_path(self, mocker, indexer):
        download = mocker.patch.object(
            indexer, "download_s3_file", return_value="/tmp/f.docx"
        )
        mocker.patch.object(indexer, "process_file")

        indexer.process_s3_file("docs/report.docx", "file-1", "kb-1", "org-1")

        assert download.call_args[0][-1] == "docx"

    def test_failure_is_reported_as_an_error_dict_not_raised(self, mocker, indexer):
        mocker.patch.object(indexer, "download_s3_file", side_effect=OSError("gone"))

        result = indexer.process_s3_file("docs/f.txt", "file-1", "kb-1", "org-1")

        assert result["file_id"] == "file-1"
        assert result["kb_id"] == "kb-1"
        assert "gone" in result["error"]

    def test_local_source_file_is_removed_afterwards(self, mocker, indexer):
        handle, path = tempfile.mkstemp(suffix=".txt")
        os.close(handle)
        mocker.patch.object(indexer, "download_s3_file", return_value=path)
        mocker.patch.object(indexer, "process_file")

        indexer.process_s3_file(path, "file-1", "kb-1", "org-1")

        assert not os.path.isfile(path)


class TestSearchAndDelete:
    """Thin delegations — assert the arguments handed to the embedding manager."""

    def test_search_queries_the_kb_table(self, indexer):
        indexer._test_embedding_manager.retrieve_avg_rag_based_examples.return_value = [
            {"chunk_text": "hit"}
        ]

        results = indexer.search("kb-1", "what is x")

        assert results == [{"chunk_text": "hit"}]
        kwargs = indexer._test_embedding_manager.retrieve_avg_rag_based_examples.call_args.kwargs
        assert kwargs["eval_id"] == "kb-1"
        assert kwargs["table_name"] == KB_TABLE_NAME
        assert kwargs["input_cols"] == [KB_INDEX_COL_NAME]

    def test_get_subset_kb_id_delegates_with_index_col_type(self, indexer):
        indexer._test_embedding_manager.get_relevant_chunks.return_value = ["doc-1"]

        assert indexer.get_subset_kb_id("query", "kb-1") == ["doc-1"]
        kwargs = indexer._test_embedding_manager.get_relevant_chunks.call_args.kwargs
        assert kwargs["eval_id"] == "kb-1"
        assert kwargs["table_name"] == KB_TABLE_NAME
        assert kwargs["filter_by"] is None

    def test_get_subset_kb_id_passes_optional_organization_filter(self, indexer):
        indexer._test_embedding_manager.get_relevant_chunks.return_value = ["doc-1"]

        assert indexer.get_subset_kb_id("query", "kb-1", organization_id="org-42") == [
            "doc-1"
        ]
        kwargs = indexer._test_embedding_manager.get_relevant_chunks.call_args.kwargs
        assert kwargs["filter_by"] == {"organization_id": "org-42"}

    @pytest.mark.parametrize(
        "sentinel",
        [False, None, "11111111-1111-1111-1111-111111111111"],
    )
    def test_get_subset_kb_id_returns_empty_list_for_no_match_or_error_sentinel(
        self, indexer, sentinel
    ):
        indexer._test_embedding_manager.get_relevant_chunks.return_value = sentinel

        assert indexer.get_subset_kb_id("query", "kb-1") == []

    def test_get_data_subset_passes_top_k_and_threshold(self, indexer):
        indexer.get_data_subset_kb_id(["a", "b"], "kb-1", top_k=7)

        kwargs = indexer._test_embedding_manager.retrieve_avg_rag_based_examples.call_args.kwargs
        assert kwargs["top_k"] == 7
        # No piece is left out for being far: the nearest ones are taken.
        assert kwargs["threshold"] == ANY_DISTANCE
        # one input_col per query
        assert kwargs["input_cols"] == [KB_INDEX_COL_NAME] * 2

    def test_get_data_subset_takes_the_nearest_pieces_once(self, indexer, mocker):
        """Runs the real retrieval over a faked vector search for two inputs."""
        manager = object.__new__(EmbeddingManager)
        mocker.patch(
            "agentic_eval.core.embeddings.embedding_manager.serving_available",
            return_value=True,
        )
        found = {
            "question": [("far", 0.9), ("both", 0.5)],
            "answer": [("near", 0.3), ("both", 0.4)],
        }
        mocker.patch.object(
            manager,
            "retrieve_rag_based_examples",
            side_effect=lambda inp, *args, **kwargs: [
                {"similarity": distance, "metadata": {KB_INDEX_COL_NAME: piece}}
                for piece, distance in found[inp]
            ],
        )
        indexer.embedding_manager = manager

        pieces = indexer.get_data_subset_kb_id(["question", "answer"], "kb-1", top_k=3)

        assert [(p["chunk_text"], p["similarity"]) for p in pieces] == [
            ("near", 0.3),
            ("both", 0.4),
            ("far", 0.9),
        ]
        assert len(indexer.get_data_subset_kb_id(["question"], "kb-1", top_k=1)) == 1

    @pytest.mark.parametrize("fault", ["embedding", "query", "no answer"])
    def test_a_failed_search_can_be_told_from_an_empty_one(self, mocker, fault):
        manager = object.__new__(EmbeddingManager)
        manager.db_client = mocker.Mock()
        search = manager.db_client.vector_similarity_search_with_threshold
        models = mocker.patch(
            "agentic_eval.core.embeddings.embedding_manager.model_manager"
        )
        models._use_serving = True
        models.text_model.return_value = [0.1]
        if fault == "embedding":
            models.text_model.side_effect = ConnectionError("no serving")
        elif fault == "query":
            search.side_effect = ConnectionError("no store")
        else:
            search.return_value = None
        asked = ("question", KB_TABLE_NAME, "kb-1", KB_INDEX_COL_NAME)

        with pytest.raises((ConnectionError, RuntimeError)):
            manager.retrieve_rag_based_examples(
                *asked, threshold=ANY_DISTANCE, raise_errors=True
            )
        # Everyone else keeps going without examples, as before.
        assert not manager.retrieve_rag_based_examples(*asked, threshold=ANY_DISTANCE)

    def test_search_embeds_the_whole_query_and_returns_top_k(self, indexer, mocker):
        """Runs the real retrieval over a faked vector search, nearest first."""
        manager = object.__new__(EmbeddingManager)
        mocker.patch(
            "agentic_eval.core.embeddings.embedding_manager.serving_available",
            return_value=True,
        )
        nearest = [
            (
                f"id-{i}",
                [0.1],
                {"item_id": f"item-{i}", KB_INDEX_COL_NAME: f"chunk {i}"},
                i / 10,
            )
            for i in range(8)
        ]
        vector_search = mocker.patch.object(
            manager, "retrieve_rag_based_examples", return_value=nearest
        )
        indexer.embedding_manager = manager

        found = indexer.search(
            kb_id="kb-1", query="refund policy for damaged items", top_k=7
        )

        vector_search.assert_called_once()
        assert vector_search.call_args.args[:4] == (
            "refund policy for damaged items",
            KB_TABLE_NAME,
            "kb-1",
            KB_INDEX_COL_NAME,
        )
        assert [chunk[KB_INDEX_COL_NAME] for chunk in found] == [
            f"chunk {i}" for i in range(7)
        ]

    @pytest.mark.parametrize(
        ("asked", "used"),
        [
            (3, 3),
            ("4", 4),
            (2.0, 2),
            (0, 1),
            (-5, 1),
            (500, KB_SEARCH_MAX_RESULTS),
            (None, KB_SEARCH_DEFAULT_RESULTS),
            ("many", KB_SEARCH_DEFAULT_RESULTS),
        ],
    )
    def test_search_makes_any_top_k_usable(self, indexer, asked, used):
        indexer.search(kb_id="kb-1", query="refund policy", top_k=asked)

        retrieve = indexer._test_embedding_manager.retrieve_avg_rag_based_examples
        kwargs = retrieve.call_args.kwargs
        assert kwargs["top_k"] == used
        assert kwargs["inputs"] == ["refund policy"]

    def test_remove_chunks_returns_ids_on_success(self, indexer):
        result = indexer.remove_chunks_from_kb("file-1", "kb-1", "org-1")

        assert result == {"file_id": "file-1", "kb_id": "kb-1"}
        indexer._test_embedding_manager.soft_delete_file_chunks.assert_called_once_with(
            "file-1", "kb-1", KB_TABLE_NAME, "org-1"
        )

    def test_remove_chunks_reports_failure_as_error_dict(self, indexer):
        indexer._test_embedding_manager.soft_delete_file_chunks.side_effect = (
            RuntimeError("delete failed")
        )

        result = indexer.remove_chunks_from_kb("file-1", "kb-1", "org-1")

        assert result["file_id"] == "file-1"
        assert result["kb_id"] == "kb-1"
        assert "delete failed" in result["error"]


def _soft_delete_manager(mocker, table_exists=True):
    """A bare ``EmbeddingManager`` whose ClickHouse client is a mock."""
    manager = object.__new__(EmbeddingManager)
    db = object.__new__(ClickHouseVectorDB)
    db.client = mocker.MagicMock()
    db.client.execute.side_effect = lambda sql, *a, **k: (
        [(1 if table_exists else 0,)] if sql.startswith("EXISTS TABLE") else []
    )
    manager.db_client = db
    return manager, db.client


class TestSoftDeleteFileChunks:
    """KB file removal tombstones rows; it must never issue a DELETE."""

    def test_issues_scoped_alter_update_never_delete(self, mocker):
        manager, client = _soft_delete_manager(mocker)

        manager.soft_delete_file_chunks("file-1", "kb-1", KB_TABLE_NAME, "org-1")

        statements = [call.args[0] for call in client.execute.call_args_list]
        mutations = [s for s in statements if s.startswith("ALTER TABLE")]
        assert len(mutations) == 1
        sql = mutations[0]
        assert sql.startswith(f"ALTER TABLE {KB_TABLE_NAME} UPDATE deleted = 1 WHERE ")
        assert "eval_id = 'kb-1'" in sql
        assert "metadata.value[indexOf(metadata.key, 'file_id')] = 'file-1'" in sql
        assert (
            "metadata.value[indexOf(metadata.key, 'organization_id')] = 'org-1'" in sql
        )
        for statement in statements:
            assert "DELETE" not in statement.replace("deleted", "")

    def test_missing_table_is_a_noop_success(self, mocker):
        manager, client = _soft_delete_manager(mocker, table_exists=False)

        manager.soft_delete_file_chunks("file-1", "kb-1", KB_TABLE_NAME, "org-1")

        statements = [call.args[0] for call in client.execute.call_args_list]
        assert statements == [f"EXISTS TABLE {KB_TABLE_NAME}"]

    def test_missing_table_does_not_fail_removal(self, mocker):
        manager, _ = _soft_delete_manager(mocker, table_exists=False)
        mocker.patch(f"{MODULE}.EmbeddingManager", return_value=manager)
        mocker.patch(f"{MODULE}.get_storage_client")

        result = KBIndexer().remove_chunks_from_kb("file-1", "kb-1", "org-1")

        assert result == {"file_id": "file-1", "kb_id": "kb-1"}

    def test_clickhouse_error_yields_error_dict(self, mocker):
        manager, client = _soft_delete_manager(mocker)
        real_execute = client.execute.side_effect

        def execute(sql, *args, **kwargs):
            if sql.startswith("ALTER TABLE"):
                raise RuntimeError("mutation failed")
            return real_execute(sql, *args, **kwargs)

        client.execute.side_effect = execute
        mocker.patch(f"{MODULE}.EmbeddingManager", return_value=manager)
        mocker.patch(f"{MODULE}.get_storage_client")

        result = KBIndexer().remove_chunks_from_kb("file-1", "kb-1", "org-1")

        assert result["file_id"] == "file-1"
        assert result["kb_id"] == "kb-1"
        assert "mutation failed" in result["error"]

    def test_hard_delete_entry_point_is_gone(self):
        assert not hasattr(EmbeddingManager, "delete_chunks")


class TestRemoveDatasetChunks:
    """Chunks of dataset rows are cleared by dataset, so file chunks stay."""

    @staticmethod
    def _indexer(mocker, table_exists=True):
        manager, client = _soft_delete_manager(mocker, table_exists=table_exists)
        mocker.patch(f"{MODULE}.EmbeddingManager", return_value=manager)
        mocker.patch(f"{MODULE}.get_storage_client")
        return KBIndexer(), client

    def test_issues_one_tombstone_scoped_to_the_dataset(self, mocker):
        indexer, client = self._indexer(mocker)

        indexer.remove_dataset_chunks_from_kb("ds-1", "kb-1", "org-1")

        exists, sql = [call.args[0] for call in client.execute.call_args_list]
        assert exists == f"EXISTS TABLE {KB_TABLE_NAME}"
        assert sql.startswith(f"ALTER TABLE {KB_TABLE_NAME} UPDATE deleted = 1 WHERE ")
        assert "eval_id = 'kb-1'" in sql
        for key, value in (
            (KB_SOURCE_DATASET_KEY, "ds-1"),
            ("organization_id", "org-1"),
        ):
            assert f"metadata.value[indexOf(metadata.key, '{key}')] = '{value}'" in sql

    def test_missing_table_is_a_noop(self, mocker):
        indexer, client = self._indexer(mocker, table_exists=False)

        indexer.remove_dataset_chunks_from_kb("ds-1", "kb-1", "org-1")

        statements = [call.args[0] for call in client.execute.call_args_list]
        assert statements == [f"EXISTS TABLE {KB_TABLE_NAME}"]

    @pytest.mark.parametrize(
        "ids", [("", "kb-1", "org-1"), ("ds-1", "", "org-1"), ("ds-1", "kb-1", "")]
    )
    def test_an_empty_id_is_refused(self, mocker, ids):
        indexer, client = self._indexer(mocker)

        with pytest.raises(ValueError, match="are required"):
            indexer.remove_dataset_chunks_from_kb(*ids)

        client.execute.assert_not_called()
