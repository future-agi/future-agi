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
from model_hub.models.develop_dataset import Dataset, Files, KnowledgeBaseFile, Row
from model_hub.services.knowledge_base_search import (
    Contents,
    Passage,
    closest_passages,
    contents_of,
    file_notes,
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
    near = pytest.approx(0.3, abs=1e-5)
    assert first == Passage("near", near, str(file.pk), exact=False)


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
    dataset = Dataset.no_workspace_objects.create(name="d", organization=organization)
    row = Row.objects.create(dataset=dataset, order=0)
    kb = _base(organization, PROCESSING)
    _store(store, kb, row.pk, "row", source_dataset_id=str(dataset.pk))
    assert _texts(kb) == []

    for status in (COMPLETED, StatusType.PARTIAL_COMPLETED.value):
        KnowledgeBaseFile.no_workspace_objects.filter(pk=kb.pk).update(status=status)
        assert _texts(kb) == ["row"]

    # A file that is added later does not hide them.
    KnowledgeBaseFile.no_workspace_objects.filter(pk=kb.pk).update(status=PROCESSING)
    _file(kb, PROCESSING)
    assert _texts(kb) == ["row"]


def test_a_base_with_thousands_of_files_can_be_searched(store, organization):
    """Only the files of the passages are looked up, not all of them."""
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
    _file(kb)
    _file(kb, PROCESSING)
    _file(kb, StatusType.NOT_STARTED.value)
    _file(kb, FAILED, name="scan.pdf")
    _file(kb, DELETING)
    _file(kb, COMPLETED, deleted=True)

    contents = contents_of(str(kb.pk))

    assert contents == Contents(1, 2, 1, ("scan.pdf",), may_hold_rows=True)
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
        updated_at=timezone.now() - timedelta(hours=13)
    )

    contents = contents_of(str(kb.pk))

    assert (contents.in_work, contents.failed_names) == (1, ("given-up.pdf",))

    # A job may wait for its worker for twelve hours.
    Files.objects.filter(pk=old.pk).update(
        updated_at=timezone.now() - timedelta(hours=11)
    )
    assert contents_of(str(kb.pk)).in_work == 2

    empty = _base(organization, PROCESSING)
    KnowledgeBaseFile.no_workspace_objects.filter(pk=empty.pk).update(
        size=900, updated_at=timezone.now() - timedelta(hours=13)
    )
    assert contents_of(str(empty.pk)) == Contents()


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

    contents = contents_of(str(kb.pk))

    assert (contents.filling, contents.may_hold_rows) == (filling, rows)
    assert bool(contents.still_reading) is filling


def test_many_missing_files_are_counted_and_long_names_shortened():
    names = ("n" * 200, "line\nbreak.pdf", *(f"{n}.pdf" for n in range(6)))

    missing = Contents(failed=8, failed_names=names[:5]).missing

    assert "n" * 80 + "..." in missing and "n" * 81 not in missing
    assert "line break.pdf, 0.pdf, 1.pdf, 2.pdf, 3 more." in missing
    assert Contents(in_work=1).still_reading.endswith(": 0 of 1 file is ready.")


def _index(monkeypatch, kb, file_id, text, dataset=None):
    """The real way into the store: cut, stored and cleaned as in a worker."""
    from agentic_eval.core.embeddings.embedding_manager import EmbeddingManager
    from model_hub.utils.kb_indexer import KBIndexer

    monkeypatch.setattr(EmbeddingManager, "text_embeddings_available", lambda _: True)
    indexer = object.__new__(KBIndexer)
    indexer.embedding_manager = EmbeddingManager()
    indexer.chunks = []
    indexer.process_content(
        text,
        str(file_id),
        str(kb.pk),
        str(kb.organization_id),
        source_dataset_id=dataset,
    )


@pytest.mark.parametrize(
    "text",
    [
        "Discount < 5%",
        "Discount > 5%",
        "Open 10:30-18:00, half price on 31/12/2026: $5 + €2 = 7!",
        "if (a != b) { return \"x\" && 'y'; } // 50% *of* [all] ~ |c|",
        "Größe ≥ 3 m², Rabatt „ja“ 😀",
        "50",
    ],
)
def test_every_sign_of_a_document_survives(store, organization, monkeypatch, text):
    """``< 5%`` and ``> 5%`` are opposite rules."""
    kb = _base(organization)
    _index(monkeypatch, kb, _file(kb).pk, text)

    [passage] = closest_passages(str(kb.pk), "question", 5).passages

    assert (passage.text, passage.exact) == (text, True)


def test_text_from_before_is_shown_and_marked(store, organization):
    kb = _base(organization)
    _store(store, kb, _file(kb).pk, "Discount 5")

    [passage] = closest_passages(str(kb.pk), "question", 5).passages

    assert (passage.text, passage.exact) == ("Discount 5", False)


def test_rows_that_were_deleted_since_are_not_shown(store, organization, monkeypatch):
    dataset = Dataset.no_workspace_objects.create(name="d", organization=organization)
    kept, gone = (Row.objects.create(dataset=dataset, order=n) for n in range(2))
    kb = _base(organization)
    for row, text in ((kept, "kept < 5"), (gone, "gone > 5")):
        _index(monkeypatch, kb, row.pk, text, dataset=str(dataset.pk))
    assert set(_texts(kb)) == {"kept < 5", "gone > 5"}

    Row.objects.filter(pk=gone.pk).update(deleted=True)

    assert _texts(kb) == ["kept < 5"]


def test_finished_text_is_found_behind_many_unfinished_pieces(store, organization):
    """The nearest hundred are of a file that is not ready."""
    kb = _base(organization)
    unfinished = _file(kb, FAILED)
    for number in range(100):
        _store(store, kb, unfinished.pk, f"unfinished {number}", 0.1)
    _store(store, kb, _file(kb).pk, "finished", 0.9)

    assert _texts(kb, limit=5) == ["finished"]


@pytest.mark.parametrize("document", ["", "policy"])
def test_a_piece_that_names_no_document_does_not_stop_the_search(
    store, organization, document
):
    kb = _base(organization)
    _store(store, kb, document, "from nowhere", 0.1)
    _store(store, kb, _file(kb).pk, "finished", 0.9)

    assert _texts(kb) == ["finished"]


def test_a_file_that_is_read_again_loses_its_earlier_pieces(
    store, organization, monkeypatch, mocker
):
    from agentic_eval.core.embeddings.embedding_manager import EmbeddingManager
    from model_hub.utils.kb_indexer import KBIndexer

    kb = _base(organization)
    file = _file(kb)
    _store(store, kb, file.pk, "Discount 5")
    monkeypatch.setattr(EmbeddingManager, "text_embeddings_available", lambda _: True)
    indexer = object.__new__(KBIndexer)
    indexer.embedding_manager = EmbeddingManager()
    indexer.bucket_name, indexer.chunks = "b", []
    mocker.patch.object(indexer, "download_s3_file", return_value="/nowhere/a.txt")
    mocker.patch.object(indexer, "process_text", return_value="Discount < 5%")

    asked = ("a.txt", str(file.pk), str(kb.pk), str(organization.pk))
    assert "error" not in indexer.process_s3_file(*asked, again=True)

    assert _texts(kb) == ["Discount < 5%"]


def test_a_finished_file_knows_that_its_text_is_exact(organization):
    kb = _base(organization, PROCESSING)
    file = _file(kb, PROCESSING)
    Files.objects.filter(pk=file.pk).update(metadata='{"size": 7, "read_again": true}')

    update_kb_status_from_files(kb.pk, completed_file_ids=[str(file.pk)])

    file.refresh_from_db()
    assert file.status == COMPLETED
    assert file_notes(file.metadata) == {"size": 7, "exact_text": True}
