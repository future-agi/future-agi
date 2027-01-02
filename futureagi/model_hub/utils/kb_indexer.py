# Standard library imports

import concurrent.futures
import os
import re
import tempfile
import threading
from dataclasses import dataclass
from itertools import zip_longest
from typing import Any
from urllib.parse import urlsplit

import structlog
from django.db import close_old_connections

from agentic_eval.core.embeddings.embedding_manager import (
    EmbeddingManager,
    log_performance,
)
from agentic_eval.core.embeddings.serving_client import SERVING_START_HINT
from agentic_eval.core_evals.fi_utils.exceptions import (
    KB_RUN_AGAIN,
    UpstreamUnavailableError,
)
from model_hub.services.document_text import (
    DocumentTextError,
    extract_document_text,
    extract_pdf_reader_text,
)
from model_hub.services.knowledge_base_search import (
    EXACT,
    closest_passages,
    stored_text,
)
from tfc.telemetry import wrap_for_thread
from tfc.utils.private_storage import fget_private_object, resolve_private_bucket
from tfc.utils.storage_client import get_storage_client

logger = structlog.get_logger(__name__)

KB_TABLE_NAME = "syn"
KB_INDEX_COL_TYPE = "text"
KB_INDEX_COL_NAME = "chunk_text"
# Metadata key naming the dataset a chunk was indexed from. Only chunks made
# from dataset rows carry it; chunks of uploaded files do not.
KB_SOURCE_DATASET_KEY = "source_dataset_id"
# Chunks one search returns by default, and at most: the vector store is asked
# for 20 candidates per query.
KB_SEARCH_DEFAULT_RESULTS = 5
KB_SEARCH_MAX_RESULTS = 20
# Cap process-wide concurrent KB indexing fan-out into ClickHouse.
_KB_CH_FANOUT_LIMIT = 8
_KB_CH_FANOUT_SEMAPHORE = threading.BoundedSemaphore(_KB_CH_FANOUT_LIMIT)

# Shown to the user as the file's / knowledge base's error.
KB_EMBEDDINGS_UNAVAILABLE_ERROR = (
    "Knowledge bases need the model serving service to embed documents, and it "
    f"is not reachable. {SERVING_START_HINT} Then upload the file again."
)


class KnowledgeBaseIndexingError(RuntimeError):
    """A file could not be indexed; the message is meant for the user."""


@dataclass
class Chunk:
    """Represents a chunk of text with metadata"""

    text: str
    file_id: str
    organization_id: str
    page_num: int
    chunk_id: str
    metadata: dict[str, Any] | None = None
    embedding: list[float] | None = None


class KBIndexer:
    """Handles loading, chunking, and indexing of PDF documents"""

    def __init__(
        self,
        doc_id: str | None = None,
    ):
        """Initialize the indexer."""
        self.embedding_manager = EmbeddingManager()
        self.chunks: list[Chunk] = []

        self.bucket_name = resolve_private_bucket()

        self.minio_client = get_storage_client()

    def load_pdf(self, pdf_path: str) -> str:
        """Load and extract text from a PDF file."""
        from pypdf import PdfReader

        try:
            return self._clean_text(extract_pdf_reader_text(PdfReader(pdf_path)))

        except ImportError as e:
            logger.error(f"Error: PDF loader import error: {str(e)}")
            raise
        except PermissionError as e:
            logger.error(f"Error: Permission denied accessing PDF {pdf_path}: {str(e)}")
            raise
        except Exception as e:
            logger.error(f"Error: Unexpected error loading PDF {pdf_path}: {str(e)}")
            raise

    @staticmethod
    def _document_text(path: str) -> str | None:
        with open(path, "rb") as document:
            try:
                return extract_document_text(document.read(), path)
            except DocumentTextError as exc:
                if str(exc) == "Document contains no extractable text.":
                    return None
                raise

    def _clean_text(self, text: str) -> str:
        """Clean and normalize extracted text."""
        if not text:
            return ""

        # Basic text cleaning
        text = text.replace("\x00", "")  # Remove null bytes
        text = " ".join(text.split())  # Normalize whitespace
        text = text.strip()

        # Remove common PDF artifacts
        artifacts = [
            r"\(cid:\d+\)",  # CID artifacts
            r"^\s*\d+\s*$",  # Standalone page numbers
            r"^\s*Page \d+\s*$",  # Page headers
        ]
        for artifact in artifacts:
            text = re.sub(artifact, "", text, flags=re.MULTILINE)

        return text

    def process_pdf(self, pdf_path: str) -> str | None:
        """Process a single PDF file.

        Args:
            pdf_path: Path to the PDF file

        Returns:
            str: knowledge base ID if successful, None otherwise
        """
        text = self.load_pdf(pdf_path)
        if not text:
            return None
        else:
            return text

    def process_text(self, text_path: str) -> str | None:
        """Process a single text file.

        Args:
            text_path: Path to the text file
        """
        return self._document_text(text_path)

    def process_docx(self, docx_path: str) -> str | None:
        """Process a single docx file.

        Args:
            docx_path: Path to the docx file
        """
        return self._document_text(docx_path)

    def process_rtf(self, rtf_path: str) -> str | None:
        """Process a single rtf file.

        Args:
            rtf_path: Path to the rtf file
        """
        return self._document_text(rtf_path)

    def _require_embeddings(self) -> None:
        if not self.embedding_manager.text_embeddings_available():
            raise KnowledgeBaseIndexingError(KB_EMBEDDINGS_UNAVAILABLE_ERROR)

    @log_performance
    def process_content(
        self,
        text: str,
        file_id: str,
        kb_id: str,
        organization_id: str,
        executor: concurrent.futures.ThreadPoolExecutor | None = None,
        source_dataset_id: str | None = None,
    ):
        """Chunk, embed and upsert one document's text.

        By default spins up its own worker pool for this call. Pass an
        existing ``executor`` (e.g. one shared across a batch of documents)
        to submit onto that instead. This call never shuts down an executor
        it didn't create itself.

        Pass ``source_dataset_id`` when the document is a dataset row. Its
        chunks then replace the ones stored for the same row before, and
        ``remove_dataset_chunks_from_kb`` can find them.
        """
        # Embedding failures are logged per chunk and skipped further down, so
        # without serving every chunk would be dropped and the file still
        # reported as indexed. Fail up front with a reason the user can act on.
        self._require_embeddings()

        # Optimize chunk size based on text length
        from langchain_text_splitters import RecursiveCharacterTextSplitter  # lazy

        chunk_size = 800
        chunk_overlap = 150

        # Update chunker with optimized parameters
        self.chunker = RecursiveCharacterTextSplitter(
            chunk_size=chunk_size,
            chunk_overlap=chunk_overlap,
            length_function=len,
            separators=["\n\n", "\n", ".", "!", "?", ";", ":", " ", ""],
            keep_separator=True,
        )

        # Create documents in batches
        documents = self.chunker.create_documents([text])

        # Process chunks in batches of 50
        batch_size = 50
        all_chunks = []

        def process_batch(batch_idx):
            try:
                close_old_connections()
                start_idx = batch_idx * batch_size
                end_idx = min(start_idx + batch_size, len(documents))
                batch_docs = documents[start_idx:end_idx]

                new_chunks = [
                    Chunk(
                        text=doc.page_content,
                        file_id=file_id,
                        organization_id=organization_id,
                        page_num=0,
                        chunk_id=f"{file_id}_{start_idx}_{j}",
                        metadata={"chunk_type": "semantic", "section_idx": start_idx},
                    )
                    for j, doc in enumerate(batch_docs)
                ]

                metadatas = [
                    {
                        "file_id": chunk.file_id,
                        "chunk_id": chunk.chunk_id,
                        KB_INDEX_COL_NAME: chunk.text,
                        EXACT: stored_text(chunk.text),
                        "organization_id": chunk.organization_id,
                    }
                    for chunk in new_chunks
                ]
                if source_dataset_id:
                    for metadata in metadatas:
                        metadata[KB_SOURCE_DATASET_KEY] = source_dataset_id
                        # The upsert replaces live rows with the same item id,
                        # so storing a row's chunk again replaces the earlier
                        # copy. It matches on this id alone, not on the
                        # knowledge base, so the id names that too.
                        metadata["item_id"] = f"{kb_id}_{metadata['chunk_id']}"

                # Process batch in parallel, throttled by the client-side CH semaphore
                try:
                    with _KB_CH_FANOUT_SEMAPHORE:
                        inserted_ids = self.embedding_manager.parallel_process_metadata(
                            eval_id=kb_id,
                            metadatas=metadatas,
                            inputs_formater=[KB_INDEX_COL_NAME],
                            table_name=KB_TABLE_NAME,
                        )
                    logger.info(
                        f"Processed batch {batch_idx + 1} of {(len(documents) + batch_size - 1) // batch_size}"
                    )
                    return new_chunks, len(inserted_ids or [])
                except Exception as e:
                    error_msg = (
                        f"Error in parallel processing for batch {batch_idx}: {str(e)}"
                    )
                    logger.error(error_msg)
                    raise RuntimeError(error_msg) from e
            except Exception as e:
                error_msg = f"Error processing batch {batch_idx}: {str(e)}"
                logger.error(error_msg)
                raise RuntimeError(error_msg) from e
            finally:
                close_old_connections()

        # Use ThreadPoolExecutor to process batches concurrently
        errors = []
        embedded_count = 0

        # Wrap function with OTel context propagation for thread safety
        wrapped_process_batch = wrap_for_thread(process_batch)

        owns_pool = executor is None
        pool = executor or concurrent.futures.ThreadPoolExecutor(max_workers=20)
        try:
            # Submit all batch processing tasks
            future_to_batch = {
                pool.submit(wrapped_process_batch, i): i
                for i in range((len(documents) + batch_size - 1) // batch_size)
            }

            # Collect results as they complete
            for future in concurrent.futures.as_completed(future_to_batch):
                batch_idx = future_to_batch[future]
                try:
                    batch_chunks, batch_embedded = future.result()
                    all_chunks.extend(batch_chunks)
                    embedded_count += batch_embedded
                except Exception as e:
                    error_msg = f"Error in batch {batch_idx}: {str(e)}"
                    logger.exception(error_msg)
                    errors.append(error_msg)
        finally:
            if owns_pool:
                pool.shutdown(wait=True)

        # After all batches are processed, check for errors
        if errors:
            error_summary = "\n".join(errors)
            raise RuntimeError(
                f"Errors occurred during batch processing:\n{error_summary}"
            )

        # Rows whose embedding failed are skipped, not raised.
        if embedded_count < len(documents):
            self._require_embeddings()
            raise KnowledgeBaseIndexingError(
                f"{len(documents) - embedded_count} of {len(documents)} chunks of "
                "this file could not be embedded, so it was not indexed. The "
                "backend logs have the embedding error."
            )

        # Update the chunks list with all processed chunks
        self.chunks.extend(all_chunks)

    def get_subset_kb_id(
        self, query: str, kb_id: str, organization_id: str | None = None
    ) -> list[str]:
        """Get matching chunk document IDs for the given query and knowledge base.

        Returns an empty list when no chunks match or when the underlying vector
        search returns a non-list sentinel (e.g. ``False`` or an error string).
        """
        filter_by = (
            {"organization_id": str(organization_id)}
            if organization_id is not None
            else None
        )
        new_kb_id = self.embedding_manager.get_relevant_chunks(
            query=query,
            table_name=KB_TABLE_NAME,
            eval_id=kb_id,
            index_col_type=[KB_INDEX_COL_TYPE],
            input_cols=KB_INDEX_COL_NAME,
            filter_by=filter_by,
        )

        if not isinstance(new_kb_id, list):
            return []
        return [str(doc_id) for doc_id in new_kb_id]

    def get_data_subset_kb_id(
        self, query: list[str], kb_id: str, top_k: int = 4
    ) -> list[dict[str, Any]]:
        """The ``top_k`` chunks closest to the texts in ``query``, each chunk once.

        The nearest one of every text comes first, then the second nearest.
        """
        ranked = [self.search(kb_id, text, top_k) for text in query]
        chunks: dict[str, dict[str, Any]] = {}
        for place in zip_longest(*ranked):
            for chunk in filter(None, place):
                chunks.setdefault(chunk[KB_INDEX_COL_NAME], chunk)
        return list(chunks.values())[:top_k]

    def search(
        self,
        kb_id,
        query: str,
        top_k: int = KB_SEARCH_DEFAULT_RESULTS,
        min_similarity: float = 0.0,
    ) -> list[dict[str, Any]]:
        """The ``top_k`` chunks closest to ``query``, nearest first.

        Raises when the search fails or documents are still being read in; an empty
        list means that there is no text.
        """
        # A model fills in top_k, so an unusable value falls back to the
        # default instead of failing the search.
        try:
            limit = int(top_k)
        except (TypeError, ValueError, OverflowError):
            limit = KB_SEARCH_DEFAULT_RESULTS

        found = closest_passages(
            str(kb_id), query, max(1, min(limit, KB_SEARCH_MAX_RESULTS))
        )
        if still_reading := found.contents.still_reading:
            raise UpstreamUnavailableError(
                "knowledge base is being read in",
                told=f"{still_reading} {KB_RUN_AGAIN}",
            )
        return [
            {KB_INDEX_COL_NAME: passage.text, "file_id": passage.document}
            for passage in found.passages
        ]

    def download_s3_file(
        self,
        base_prefix: str,
        organization_id: str,
        kb_id: str,
        file_id: str,
        temp_dir: str,
        file_extension: str,
    ) -> None:
        """Download a single file from an S3 folder to a temporary directory."""
        # Construct the file path
        # file_path = f"{base_prefix}/{organization_id}/{kb_id}/{file_id}"
        file_name = f"{file_id}.{file_extension}"
        try:
            object_key = f"knowledge-base/{kb_id}/{file_name}"

            # Create local file path
            local_path = os.path.join(temp_dir, file_name)

            # Download the file
            fget_private_object(object_key, local_path, client=self.minio_client)

            logger.info(f"Successfully downloaded {file_name} to {temp_dir}")
            return local_path

        except Exception as e:
            logger.exception(
                f"Error downloading from S3: {str(e)}. "
                f"Bucket: {self.bucket_name}, Object Key: {object_key}"
            )
            raise

    def process_file(
        self, file_path: str, file_id: str, kb_id: str, organization_id: str
    ) -> None:
        """Process a single file from a temporary directory."""
        # Get the file extension (case-insensitive)
        file_extension = os.path.splitext(file_path)[1].lower()

        # Process the file based on its extension
        if file_extension == ".pdf":
            text = self.process_pdf(file_path)
        elif file_extension in (".txt", ".md"):
            text = self.process_text(file_path)
        elif file_extension == ".docx":
            text = self.process_docx(file_path)
        elif file_extension == ".rtf":
            text = self.process_rtf(file_path)
        else:
            raise ValueError(
                f"Unsupported file format '{file_extension or '(none)'}' for file ID: {file_id}. "
                "Supported formats: PDF, DOCX, TXT, MD, RTF."
            )
        if text:
            self.process_content(text, file_id, kb_id, organization_id)
        else:
            raise ValueError(f"No content extracted from file with ID: {file_id}")

    def process_s3_file(
        self,
        filepath: str,
        file_id: str,
        kb_id: str,
        organization_id: str,
        again: bool = False,
    ) -> str | None:
        """Process a single file from an S3 folder using folder_name, folder_id, and file_name.

        Args:
            folder_name: The name of the folder (e.g., 'uploads')
            folder_id: The folder ID in S3
            file_name: The name of the file to process
            again: The file was read before; its earlier pieces go first. When
                that fails the file fails, or old and new text would stand side
                by side.

        Returns:
            str: Document ID if successful, None otherwise
        """
        try:
            # Download the file
            # upload_file_to_s3(filepath, kb_id, file_id, self.bucket_name)
            tempdir = tempfile.mkdtemp()
            localpath = self.download_s3_file(
                self.bucket_name,
                organization_id,
                kb_id,
                file_id,
                tempdir,
                urlsplit(filepath).path.split(".")[-1],
            )

            if again:
                self.embedding_manager.soft_delete_file_chunks(
                    file_id, kb_id, KB_TABLE_NAME, organization_id
                )
            # Process the file
            self.process_file(localpath, file_id, kb_id, organization_id)
            return {"file_id": file_id, "kb_id": kb_id}
        except Exception as e:
            logger.exception(f"Error processing file: {str(e)}")
            return {"file_id": file_id, "kb_id": kb_id, "error": str(e)}
        finally:
            try:
                # Delete the file
                if os.path.isfile(filepath):
                    os.remove(filepath)
            except Exception as e:
                logger.error(f"Error removing file {filepath}: {str(e)}")

    def remove_chunks_from_kb(
        self, file_id: str, kb_id: str, organization_id: str
    ) -> dict:
        """
        Remove a file's chunks from the knowledge base.

        Soft delete only: chunks are tombstoned (``deleted = 1``), never
        physically deleted. Retrieval filters on ``deleted = 0``.

        Args:
            file_id (str): The file whose chunks are removed
            kb_id (str): The knowledge base ID associated with the chunks
            organization_id (str): The organization that owns the chunks

        Returns:
            ``{"file_id", "kb_id"}`` on success, plus ``"error"`` on failure.
        """
        try:
            self.embedding_manager.soft_delete_file_chunks(
                file_id, kb_id, KB_TABLE_NAME, organization_id
            )
            return {"file_id": file_id, "kb_id": kb_id}
        except Exception as e:
            logger.exception(f"Error deleting chunks from knowledge base: {str(e)}")
            return {"file_id": file_id, "kb_id": kb_id, "error": str(e)}

    def remove_dataset_chunks_from_kb(
        self, dataset_id: str, kb_id: str, organization_id: str
    ) -> None:
        """Soft delete the chunks a knowledge base holds for one dataset's rows.

        One mutation whatever the row count. Chunks of uploaded files carry no
        dataset id, so they never match. All three ids are required so the
        scope can never widen.
        """
        if not dataset_id or not kb_id or not organization_id:
            raise ValueError("dataset_id, kb_id and organization_id are required")
        db_client = self.embedding_manager.db_client
        if not db_client.client.execute(f"EXISTS TABLE {KB_TABLE_NAME}")[0][0]:
            # The first upsert creates the table; nothing is stored before it.
            return
        db_client.mark_deleted_by_metadata(
            KB_TABLE_NAME,
            {
                KB_SOURCE_DATASET_KEY: dataset_id,
                "organization_id": organization_id,
            },
            eval_id=kb_id,
        )

    def remove_all_chunks_from_kb(self, kb_id: str, organization_id: str) -> None:
        """Remove every chunk of a knowledge base, including ones ingested
        from dataset rows, which have no ``Files`` record to delete by."""
        self.embedding_manager.delete_kb_chunks(kb_id, KB_TABLE_NAME, organization_id)


def main():
    # Example usage
    indexer = KBIndexer()

    # Process PDFs
    kb_id = indexer.process_directory("/app/backend/documents", "123", "456")

    # Search
    results = indexer.search(kb_id, "Explain the concept of MapReduce?")

    for result in results:
        print(result)


if __name__ == "__main__":
    main()
