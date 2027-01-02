"""Find the text of a knowledge base that is closest in meaning to a question.

Only finished documents take part: files that are completely read in and not being
removed, and rows of a dataset that still exist. The vector store cannot tell: it gets
the pieces of an upload one by one, and a removal can overtake an upload. So the store
names candidates, and the documents they come from are looked up before anything is
shown.
"""

from __future__ import annotations

import base64
import json
import uuid
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from django.db.models import Count, Q
from django.utils import timezone

from model_hub.models.choices import StatusType
from model_hub.models.develop_dataset import KnowledgeBaseFile, Row
from model_hub.services.knowledge_base_scope import shown_knowledge_base_status

_COMPLETED = StatusType.COMPLETED.value
_DELETING = StatusType.DELETING.value
_PROCESSING = StatusType.PROCESSING.value
IN_WORK = (
    StatusType.NOT_STARTED.value,
    StatusType.QUEUED.value,
    StatusType.UPLOADING.value,
    StatusType.RUNNING.value,
    _PROCESSING,
)
# A job waits at most this long for a worker (``run_job`` in the Temporal drop-in),
# and the worker sets the file's date when it starts. A file without a sign of life
# for longer was given up: nobody will finish it, but it can be started again.
GIVEN_UP_AFTER = timedelta(hours=12)
GIVEN_UP = "Reading this file in was given up. Start it again."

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


def file_notes(metadata: Any) -> dict[str, Any]:
    """A file's metadata, which is stored as an object or as its JSON text."""
    if isinstance(metadata, str):
        try:
            metadata = json.loads(metadata)
        except ValueError:
            return {}
    return dict(metadata) if isinstance(metadata, dict) else {}


def given_up() -> Q:
    """Files that nobody reads in any more although their status says so."""
    return Q(status__in=IN_WORK, updated_at__lt=timezone.now() - GIVEN_UP_AFTER)


def stored_text(text: str) -> str:
    """``text`` in letters that the vector store keeps as they are."""
    return base64.urlsafe_b64encode(text.encode()).decode().rstrip("=")


def _read_text(stored: str) -> str:
    return base64.urlsafe_b64decode(stored + "=" * (-len(stored) % 4)).decode()


_CANDIDATES = """
SELECT
    ifNull(metadata.value[indexOf(metadata.key, 'exact_text')], '') AS exact,
    ifNull(metadata.value[indexOf(metadata.key, 'chunk_text')], '') AS plain,
    ifNull(metadata.value[indexOf(metadata.key, 'file_id')], '') AS document,
    has(metadata.key, 'source_dataset_id') AS is_row,
    cosineDistance(vector, %(vector)s) AS distance
FROM syn
WHERE deleted = 0
  AND eval_id = %(kb_id)s
  AND metadata.value[indexOf(metadata.key, 'organization_id')] = %(organization_id)s
  AND metadata.value[indexOf(metadata.key, 'input_type')] = 'text'
  AND (notEmpty(exact) OR notEmpty(plain))
ORDER BY distance, id
LIMIT %(limit)s OFFSET %(offset)s
"""


@dataclass(frozen=True)
class Passage:
    """A piece of a document. ``distance`` is 0 at best and never above 2."""

    text: str
    distance: float
    document: str  # the ID of the file or of the row
    is_row: bool = False
    # False for text from before signs such as < > % were kept.
    exact: bool = True


@dataclass(frozen=True)
class Contents:
    """The documents of a knowledge base at one moment."""

    ready: int = 0  # files that are completely read in
    in_work: int = 0
    failed: int = 0  # files that could not be read in, or were given up
    failed_names: tuple[str, ...] = ()  # of the first few
    # Rows of a dataset that the knowledge base was filled from.
    may_hold_rows: bool = False
    filling: bool = False

    @property
    def searchable(self) -> bool:
        return bool(self.ready or self.may_hold_rows)

    @property
    def still_reading(self) -> str:
        """A sentence for a person while documents are being read in, else ""."""
        if self.in_work:
            files = self.ready + self.in_work + self.failed
            return (
                f"The knowledge base is still being read in: {self.ready} of {files} "
                f"file{'' if files == 1 else 's'} "
                f"{'is' if 1 in (self.ready, files) else 'are'} ready."
            )
        return "The knowledge base is still being read in." if self.filling else ""

    @property
    def missing(self) -> str:
        """A sentence that names the files that could not be read in, else ""."""
        if not self.failed:
            return ""
        names = []
        for name in self.failed_names:
            name = " ".join(name.split())
            names.append(
                name if len(name) <= _MAX_NAME_CHARS else name[:_MAX_NAME_CHARS] + "..."
            )
        if more := self.failed - len(names):
            names.append(f"{more} more")
        they = "it" if self.failed == 1 else "they"
        return f"Not searched, because {they} could not be read in: {', '.join(names)}."


@dataclass(frozen=True)
class Found:
    passages: list[Passage]
    contents: Contents


def _knowledge_base(kb_id: str) -> KnowledgeBaseFile | None:
    return KnowledgeBaseFile.no_workspace_objects.filter(
        pk=kb_id, deleted=False
    ).first()


def contents_of(kb_id: str) -> Contents:
    """What knowledge base ``kb_id`` holds now. The caller has checked that it may be
    read."""
    kb = _knowledge_base(kb_id)
    return Contents() if kb is None else _contents(kb)


def _contents(kb: KnowledgeBaseFile) -> Contents:
    files = kb.files.filter(deleted=False)
    counted = files.aggregate(
        all=Count("pk"),
        ready=Count("pk", filter=Q(status=_COMPLETED)),
        removing=Count("pk", filter=Q(status=_DELETING)),
        given_up=Count("pk", filter=given_up()),
        in_work=Count("pk", filter=Q(status__in=IN_WORK)),
    )
    in_work = counted["in_work"] - counted["given_up"]
    failed = counted["all"] - counted["ready"] - counted["removing"] - in_work
    names: tuple[str, ...] = ()
    if failed:
        names = tuple(
            files.exclude(status__in=(_COMPLETED, _DELETING, *IN_WORK))
            .union(files.filter(given_up()))
            .order_by("name")
            .values_list("name", flat=True)[:_MAX_NAMED]
        )
    # The status of the knowledge base is set by whatever works on it. With no file in
    # work and none being removed, that is the reading in of a dataset.
    filling = (
        not in_work
        and not counted["removing"]
        and shown_knowledge_base_status(kb) == _PROCESSING
        and kb.updated_at > timezone.now() - GIVEN_UP_AFTER
    )
    return Contents(
        ready=counted["ready"],
        in_work=in_work,
        failed=failed,
        failed_names=names,
        may_hold_rows=bool(counted["all"])
        or kb.status in (_COMPLETED, StatusType.PARTIAL_COMPLETED.value),
        filling=filling,
    )


def _is_id(value: str) -> bool:
    try:
        uuid.UUID(value)
    except ValueError:
        return False
    return True


def _finished(kb: KnowledgeBaseFile, passages: Iterable[Passage]) -> set[str]:
    """The documents of ``passages`` that are finished now."""
    # Old pieces can name no document, or one that is no ID.
    passages = [passage for passage in passages if _is_id(passage.document)]
    rows = {p.document for p in passages if p.is_row}
    files = {p.document for p in passages if not p.is_row}
    finished = kb.files.filter(
        pk__in=files, deleted=False, status=_COMPLETED
    ).values_list("pk", flat=True)
    there = Row.no_workspace_objects.filter(pk__in=rows, deleted=False).values_list(
        "pk", flat=True
    )
    return {str(pk) for pk in (*finished, *there)}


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

    kb = _knowledge_base(kb_id)
    contents = Contents() if kb is None else _contents(kb)
    if kb is None or not contents.searchable:
        return Found([], contents)
    embed = model_manager.text_model
    if embed is None:
        raise RuntimeError("Text cannot be embedded without model serving")
    vector = [float(x) for x in embed(query)]

    found: dict[str, Passage] = {}
    offset, batch = 0, max(4 * limit, 40)
    store = ClickHouseVectorDB()
    try:
        while len(found) < limit:
            rows = store.execute_read(
                _CANDIDATES,
                {
                    "vector": vector,
                    "kb_id": str(kb.pk),
                    "organization_id": str(kb.organization_id),
                    "limit": batch,
                    "offset": offset,
                },
            )
            candidates = [
                Passage(
                    text=_read_text(exact) if exact else plain,
                    distance=distance,
                    document=document,
                    is_row=bool(is_row),
                    exact=bool(exact),
                )
                for exact, plain, document, is_row, distance in rows
            ]
            finished = _finished(kb, candidates)
            for passage in candidates:
                if passage.document in finished:
                    # The same text can stand in two files, or twice after a retry.
                    found.setdefault(passage.text, passage)
            if len(rows) < batch:
                break
            offset += batch
            batch *= 4
    finally:
        store.close()
    return Found(list(found.values())[:limit], contents)


def still_finished(kb_id: str, passages: list[Passage]) -> list[Passage]:
    """Those of ``passages`` whose documents were not removed or replaced since."""
    kb = _knowledge_base(kb_id)
    finished = _finished(kb, passages) if kb is not None else set()
    return [passage for passage in passages if passage.document in finished]


def finished_files(kb_id: str, file_ids: Iterable[str]) -> set[str]:
    """Those of ``file_ids`` that are finished files of knowledge base ``kb_id``."""
    passages = [Passage("", 0.0, file_id) for file_id in file_ids]
    return {passage.document for passage in still_finished(kb_id, passages)}
