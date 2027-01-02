"""Find the text of a knowledge base that is closest in meaning to a question.

Only documents that are completely indexed and not deleted are searched. Which
ones those are is read from the database for every search: the vector store gets
the pieces of an upload one by one, and a removal can overtake an upload.
"""

from __future__ import annotations

import base64
import json
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from django.utils import timezone

from model_hub.models.choices import StatusType
from model_hub.models.develop_dataset import KnowledgeBaseFile
from model_hub.services.knowledge_base_scope import shown_knowledge_base_status

_COMPLETED = StatusType.COMPLETED.value
_DELETING = StatusType.DELETING.value
_IN_WORK = frozenset(
    {
        StatusType.NOT_STARTED.value,
        StatusType.QUEUED.value,
        StatusType.UPLOADING.value,
        StatusType.RUNNING.value,
        StatusType.PROCESSING.value,
    }
)
# One run reads files in for an hour at most, after it has waited ten minutes for
# their upload. What is in work for longer was given up, and nobody will finish it.
_READING_IN_ENDS_AFTER = timedelta(hours=3)
# The vector store drops signs such as < > % : / $ + from every value it is given, so
# the text is kept a second time in letters that it leaves alone. The same word in the
# metadata of a file says that all of its pieces have it.
EXACT = "exact_text"
SIGNS_ARE_MISSING = (
    "Signs such as < > % : / $ are missing from the stored text of this file. Read it "
    "again to store it unchanged."
)
# The note on a file whose earlier pieces have to go before it is read again.
READ_AGAIN = "read_again"

# How many files that could not be read are named, and how much of a long name.
_MAX_NAMED = 5
_MAX_NAME_CHARS = 80

# ClickHouse reads at most this much of a statement by default. An ID in the list
# of files takes 39 characters, so a large knowledge base needs more.
_STATEMENT_BYTES = 262_144
_FILE_ID_BYTES = 40


def file_notes(metadata: Any) -> dict[str, Any]:
    """A file's metadata, which is stored as an object or as its JSON text."""
    if isinstance(metadata, str):
        try:
            metadata = json.loads(metadata)
        except ValueError:
            return {}
    return dict(metadata) if isinstance(metadata, dict) else {}


def stored_text(text: str) -> str:
    """``text`` in letters that the vector store keeps as they are."""
    return base64.urlsafe_b64encode(text.encode()).decode().rstrip("=")


def _read_text(stored: str) -> str:
    return base64.urlsafe_b64decode(stored + "=" * (-len(stored) % 4)).decode()


# A document is a file of the knowledge base, or a row of a dataset it was filled
# from. Rows have no file; their pieces name the dataset.
_CLOSEST = """
SELECT
    ifNull(metadata.value[indexOf(metadata.key, 'exact_text')], '') AS exact,
    ifNull(metadata.value[indexOf(metadata.key, 'chunk_text')], '') AS plain,
    ifNull(metadata.value[indexOf(metadata.key, 'file_id')], '') AS document,
    cosineDistance(vector, %(vector)s) AS distance
FROM syn
WHERE deleted = 0
  AND eval_id = %(kb_id)s
  AND metadata.value[indexOf(metadata.key, 'organization_id')] = %(organization_id)s
  AND metadata.value[indexOf(metadata.key, 'input_type')] = 'text'
  AND (notEmpty(exact) OR notEmpty(plain))
  AND (
    has(%(files)s, document)
    OR (%(rows)s = 1 AND has(metadata.key, 'source_dataset_id'))
  )
ORDER BY distance
LIMIT %(limit)s
"""


@dataclass(frozen=True)
class Passage:
    """A piece of a document. ``distance`` is 0 at best and never above 2."""

    text: str
    distance: float
    file_id: str
    # False for text from before signs such as < > % were kept.
    exact: bool = True


@dataclass(frozen=True)
class Contents:
    """The documents of a knowledge base at one moment."""

    ready: tuple[str, ...] = ()  # the IDs of the files that are completely read in
    in_work: int = 0
    failed: tuple[str, ...] = ()  # the names of the files that could not be read in
    # Rows of a dataset that the knowledge base was filled from: whether they can be
    # searched, and whether they are still being read in.
    rows: bool = False
    filling: bool = False

    @property
    def still_reading(self) -> str:
        """A sentence for a person while documents are being read in, else ""."""
        if self.in_work:
            ready = len(self.ready)
            files = ready + self.in_work + len(self.failed)
            return (
                f"The knowledge base is still being read in: {ready} of {files} "
                f"file{'' if files == 1 else 's'} "
                f"{'is' if 1 in (ready, files) else 'are'} ready."
            )
        return "The knowledge base is still being read in." if self.filling else ""

    @property
    def missing(self) -> str:
        """A sentence that names the files that could not be read in, else ""."""
        if not self.failed:
            return ""
        names = []
        for name in self.failed[:_MAX_NAMED]:
            name = " ".join(name.split())
            names.append(
                name if len(name) <= _MAX_NAME_CHARS else name[:_MAX_NAME_CHARS] + "..."
            )
        if more := len(self.failed) - len(names):
            names.append(f"{more} more")
        they = "it" if len(self.failed) == 1 else "they"
        return f"Not searched, because {they} could not be read in: {', '.join(names)}."


@dataclass(frozen=True)
class Found:
    passages: list[Passage]
    contents: Contents


def _in_work(status: str, since: datetime) -> bool:
    return status in _IN_WORK and timezone.now() - since < _READING_IN_ENDS_AFTER


def contents_of(kb_id: str) -> tuple[KnowledgeBaseFile | None, Contents]:
    """Knowledge base ``kb_id`` and what it holds now. Without rights: the caller has
    checked that it may be read."""
    kb = KnowledgeBaseFile.no_workspace_objects.filter(pk=kb_id, deleted=False).first()
    if kb is None:
        return None, Contents()
    files = list(
        kb.files.filter(deleted=False).values_list("pk", "name", "status", "updated_at")
    )
    return kb, Contents(
        ready=tuple(str(pk) for pk, _, status, _ in files if status == _COMPLETED),
        in_work=sum(_in_work(status, since) for _, _, status, since in files),
        failed=tuple(
            name
            for _, name, status, since in files
            if status not in (_COMPLETED, _DELETING) and not _in_work(status, since)
        ),
        # Without files the status of the knowledge base is the one of its rows.
        rows=bool(files)
        or kb.status in (_COMPLETED, StatusType.PARTIAL_COMPLETED.value),
        filling=not files
        and shown_knowledge_base_status(kb) == StatusType.PROCESSING.value
        and _in_work(kb.status, kb.updated_at),
    )


def closest_passages(kb_id: str, query: str, limit: int) -> Found:
    """The ``limit`` passages closest to ``query``, the nearest first.

    No distance tells an answer from other text, so nothing is left out for being
    far away. Measured on ten documents (manuals, price lists, tables, contracts,
    short rows; English and German): the piece with the answer to 56 questions
    lies at 0.27 to 1.03, the closest piece for 20 questions without an answer at
    0.56 to 1.09.

    No passages means that there is no text to search. A search that fails raises.
    The caller has checked that the knowledge base may be read.
    """
    from agentic_eval.core.database.ch_vector import ClickHouseVectorDB
    from agentic_eval.core.embeddings.embedding_manager import model_manager

    embed = model_manager.text_model
    if embed is None:
        raise RuntimeError("Text cannot be embedded without model serving")
    vector = embed(query)

    kb, contents = contents_of(kb_id)
    if kb is None or not (contents.ready or contents.rows):
        return Found([], contents)

    store = ClickHouseVectorDB()
    try:
        found = store.execute_read(
            _CLOSEST,
            {
                "vector": [float(x) for x in vector],
                "kb_id": str(kb.pk),
                "organization_id": str(kb.organization_id),
                "files": list(contents.ready) or [""],
                "rows": int(contents.rows),
                "limit": int(limit),
            },
            settings={
                "max_query_size": _STATEMENT_BYTES
                + _FILE_ID_BYTES * len(contents.ready)
            },
        )
    finally:
        store.close()
    return Found(
        [
            Passage(
                _read_text(exact) if exact else plain, distance, file_id, bool(exact)
            )
            for exact, plain, file_id, distance in found
        ],
        contents,
    )
