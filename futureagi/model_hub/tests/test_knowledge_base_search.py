"""Which text of a knowledge base a search may show, on a real vector store.

The pieces of an upload are stored one by one, so the store alone cannot tell a
finished document from one that failed, is still in work or was removed meanwhile.
"""

from __future__ import annotations

import os
import uuid
from datetime import timedelta

import pytest
from django.utils import timezone

from accounts.models.organization import Organization
from agentic_eval.core.database.ch_vector import ClickHouseVectorDB
from agentic_eval.core.embeddings import embedding_manager
from conftest import _ch_test_native_port, _open_ch_test_native_client
from model_hub.models.choices import StatusType
from model_hub.models.develop_dataset import Files, KnowledgeBaseFile
from model_hub.services.knowledge_base_search import (
    Contents,
    Passage,
    closest_passages,
    contents_of,
)
from model_hub.utils.kb_helpers import update_kb_status_from_files

pytestmark = pytest.mark.django_db

COMPLETED = StatusType.COMPLETED.value
PROCESSING = StatusType.PROCESSING.value
FAILED = StatusType.FAILED.value
DELETING = StatusType.DELETING.value
_DIM = 384


def _vector(distance: float) -> list[float]:
    """A vector at this cosine distance from the question's."""
    near = 1 - distance
    return [near, (1 - near * near) ** 0.5] + [0.0] * (_DIM - 2)


@pytest.fixture
def embedding(monkeypatch):
    """The question's vector, without model serving."""
    monkeypatch.setattr(
        type(embedding_manager.model_manager),
        "text_model",
        property(lambda _self: lambda _text: _vector(0)),
    )


@pytest.fixture
def store(monkeypatch, embedding):
    """The test ClickHouse, never another one: see the root conftest."""
    from django.conf import settings

    ch = getattr(settings, "CLICKHOUSE", {}) or {}
    database = str(ch.get("CH_DATABASE") or "test_tfc")
    _open_ch_test_native_client(owned_database=database).disconnect()
    monkeypatch.setenv("CH_HOST", os.environ.get("CH25_HOST", "127.0.0.1"))
    monkeypatch.setenv("CH_PORT", str(_ch_test_native_port().port))
    monkeypatch.setenv("CH_USERNAME", str(ch.get("CH_USERNAME") or "default"))
    monkeypatch.setenv("CH_PASSWORD", str(ch.get("CH_PASSWORD") or ""))
    monkeypatch.setenv("CH_DATABASE", database)
    db = ClickHouseVectorDB()
    db.create_table("syn")
    yield db
    db.close()


@pytest.fixture
def organization():
    return Organization.objects.create(name="Search Organization")


def _base(organization, status=COMPLETED):
    return KnowledgeBaseFile.no_workspace_objects.create(
        name="Handbook", organization=organization, status=status, created_by="Test"
    )


def _file(kb, status=COMPLETED, deleted=False, name="a.txt"):
    file = Files.objects.create(name=name, status=status, deleted=deleted)
    kb.files.add(file)
    return file


def _store(db, kb, document, text, distance=0.5, **changed):
    metadata = {
        "file_id": str(document),
        "chunk_id": f"{document}_{text}",
        "chunk_text": text,
        "organization_id": str(kb.organization_id),
        "input_type": "text",
        "item_id": str(uuid.uuid4()),
        **changed,
    }
    return db.upsert_vector(
        table_name="syn",
        eval_id=str(kb.pk),
        vector=_vector(distance),
        metadata={key: value for key, value in metadata.items() if value is not None},
        unique_keys=["item_id"],
    )


def _texts(kb, limit=20):
    found = closest_passages(str(kb.pk), "question", limit)
    return [passage.text for passage in found.passages]


def test_the_nearest_passages_come_first_and_a_far_one_is_not_left_out(
    store, organization
):
    kb = _base(organization)
    file = _file(kb)
    for text, distance in (("far", 1.1), ("near", 0.3), ("middle", 0.7)):
        _store(store, kb, file.pk, text, distance)

    assert _texts(kb) == ["near", "middle", "far"]
    assert _texts(kb, limit=2) == ["near", "middle"]
    [first] = closest_passages(str(kb.pk), "question", 1).passages
    assert first == Passage("near", pytest.approx(0.3, abs=1e-5), str(file.pk))


def test_only_documents_that_are_finished_and_not_removed_are_searched(
    store, organization
):
    """Each has a live piece in the store: one that failed after its first piece,
    one still in work, one that is being removed, and one whose last piece was
    stored after it had been removed."""
    kb = _base(organization)
    _store(store, kb, _file(kb).pk, "finished", 0.9)
    for text, status, deleted in (
        ("failed half way", FAILED, False),
        ("in work", PROCESSING, False),
        ("being removed", DELETING, False),
        ("stored after its removal", COMPLETED, True),
    ):
        _store(store, kb, _file(kb, status, deleted).pk, text, 0.1)
    _store(store, kb, uuid.uuid4(), "of no known file", 0.1)

    assert _texts(kb) == ["finished"]


def test_a_document_that_fails_leaves_a_base_without_text(store, organization):
    kb = _base(organization, FAILED)
    _store(store, kb, _file(kb, FAILED).pk, "first piece")

    assert _texts(kb) == []


@pytest.mark.parametrize(
    "changed",
    [
        {"input_type": "image"},
        {"input_type": None},
        {"chunk_text": None},
        {"chunk_text": ""},
        {"organization_id": "another"},
    ],
    ids=["image", "no-type", "no-text", "empty-text", "other-organization"],
)
def test_pieces_without_readable_text_are_no_text(store, organization, changed):
    kb = _base(organization)
    _store(store, kb, _file(kb).pk, "piece", **changed)

    assert _texts(kb) == []


def test_rows_of_a_dataset_count_once_the_base_is_filled(store, organization):
    """Rows have no file, so the status of the knowledge base decides."""
    kb = _base(organization, PROCESSING)
    _store(store, kb, uuid.uuid4(), "row", source_dataset_id=str(uuid.uuid4()))
    assert _texts(kb) == []

    for status in (COMPLETED, StatusType.PARTIAL_COMPLETED.value):
        KnowledgeBaseFile.no_workspace_objects.filter(pk=kb.pk).update(status=status)
        assert _texts(kb) == ["row"]

    # A file that is added later does not hide them.
    KnowledgeBaseFile.no_workspace_objects.filter(pk=kb.pk).update(status=PROCESSING)
    _file(kb, PROCESSING)
    assert _texts(kb) == ["row"]


def test_a_base_with_thousands_of_files_can_be_searched(store, organization):
    """Their IDs alone are longer than a statement may be by default."""
    kb = _base(organization)
    files = Files.objects.bulk_create(
        [Files(name=f"{n}.txt", status=COMPLETED) for n in range(8_000)]
    )
    kb.files.add(*files)
    _store(store, kb, files[-1].pk, "the last one")

    assert _texts(kb) == ["the last one"]


def test_a_deleted_base_has_no_text(store, organization):
    kb = _base(organization)
    _store(store, kb, _file(kb).pk, "piece")
    KnowledgeBaseFile.no_workspace_objects.filter(pk=kb.pk).update(deleted=True)

    assert _texts(kb) == []


@pytest.mark.parametrize("fault", ["no serving", "embedding", "store"])
def test_a_search_that_fails_raises(monkeypatch, mocker, organization, fault):
    """An empty list would read like a knowledge base without text."""
    model = mocker.Mock(return_value=_vector(0))
    if fault == "embedding":
        model.side_effect = ConnectionError("no answer")
    monkeypatch.setattr(
        type(embedding_manager.model_manager),
        "text_model",
        property(lambda _self: None if fault == "no serving" else model),
    )
    client = mocker.patch("agentic_eval.core.database.ch_vector.ClickHouseVectorDB")
    client.return_value.execute_read.side_effect = ConnectionError("no answer")
    kb = _base(organization)
    _file(kb)

    with pytest.raises((RuntimeError, ConnectionError)):
        closest_passages(str(kb.pk), "question", 5)
    if fault == "store":
        client.return_value.close.assert_called_once_with()


def test_a_file_that_is_being_removed_is_not_completed_by_its_upload(organization):
    """The upload ends while the removal waits for a worker."""
    kb = _base(organization, PROCESSING)
    removed, other = _file(kb, DELETING), _file(kb, PROCESSING)

    update_kb_status_from_files(
        kb.pk, completed_file_ids=[str(removed.pk), str(other.pk)]
    )

    removed.refresh_from_db()
    other.refresh_from_db()
    assert (removed.status, other.status) == (DELETING, COMPLETED)


def test_what_a_base_holds_is_told_by_its_files(organization):
    """A file that is being removed, or is gone, is neither ready nor missing."""
    kb = _base(organization, PROCESSING)
    ready = _file(kb)
    _file(kb, PROCESSING)
    _file(kb, StatusType.NOT_STARTED.value)
    _file(kb, FAILED, name="scan.pdf")
    _file(kb, DELETING)
    _file(kb, COMPLETED, deleted=True)

    _, contents = contents_of(str(kb.pk))

    assert contents == Contents((str(ready.pk),), 2, ("scan.pdf",), rows=True)
    assert contents.still_reading == (
        "The knowledge base is still being read in: 1 of 4 files is ready."
    )
    assert contents.missing == (
        "Not searched, because it could not be read in: scan.pdf."
    )


def test_a_file_that_was_given_up_does_not_block_the_base_for_ever(organization):
    """Its run has died and will not come back to it."""
    kb = _base(organization)
    _file(kb)
    old = _file(kb, PROCESSING, name="given-up.pdf")
    _file(kb, PROCESSING)
    Files.objects.filter(pk=old.pk).update(
        updated_at=timezone.now() - timedelta(hours=4)
    )

    _, contents = contents_of(str(kb.pk))

    assert (contents.in_work, contents.failed) == (1, ("given-up.pdf",))

    empty = _base(organization, PROCESSING)
    KnowledgeBaseFile.no_workspace_objects.filter(pk=empty.pk).update(
        size=900, updated_at=timezone.now() - timedelta(hours=4)
    )
    assert contents_of(str(empty.pk))[1] == Contents()


@pytest.mark.parametrize(
    ("status", "size", "filling", "rows"),
    [
        # A knowledge base that is filled from a dataset has the size of its cells.
        (PROCESSING, 900, True, False),
        # One that never got anything can stand on "Processing" for ever.
        (PROCESSING, None, False, False),
        (COMPLETED, 900, False, True),
        (FAILED, 900, False, False),
    ],
)
def test_a_base_without_files_is_told_by_its_own_status(
    organization, status, size, filling, rows
):
    kb = _base(organization, status)
    KnowledgeBaseFile.no_workspace_objects.filter(pk=kb.pk).update(size=size)

    _, contents = contents_of(str(kb.pk))

    assert (contents.filling, contents.rows) == (filling, rows)
    assert bool(contents.still_reading) is filling


def test_many_missing_files_are_counted_and_long_names_shortened():
    names = ("n" * 200, "line\nbreak.pdf", *(f"{n}.pdf" for n in range(6)))

    missing = Contents(failed=names).missing

    assert "n" * 80 + "..." in missing and "n" * 81 not in missing
    assert "line break.pdf, 0.pdf, 1.pdf, 2.pdf, 3 more." in missing
    assert Contents(in_work=1).still_reading.endswith(": 0 of 1 file is ready.")
