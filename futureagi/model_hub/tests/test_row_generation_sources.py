"""Reference rows and knowledge-base passages for generated rows stay in scope.

A generation request may name saved rows of the target dataset and a knowledge
base. Rows are read only from that dataset, a knowledge base only from the
caller's organization and workspace, and passages only from one that finished
indexing.
"""

import json
import uuid
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from rest_framework.exceptions import NotFound, ValidationError

from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from model_hub.models.choices import SourceChoices, StatusType
from model_hub.models.develop_dataset import (
    Cell,
    Column,
    Dataset,
    KnowledgeBaseFile,
    Row,
)
from model_hub.services import row_generation_sources as sources
from model_hub.services.row_generation import (
    GenerationOutputError,
    encode_value,
    writable_columns,
)
from model_hub.utils.workspace_scope import scoped_knowledge_base_queryset


def _request(user, organization, workspace):
    return SimpleNamespace(user=user, organization=organization, workspace=workspace)


def _dataset(organization, workspace, user, name="Support"):
    dataset = Dataset.objects.create(
        name=name, organization=organization, workspace=workspace, user=user
    )
    question = Column.objects.create(
        dataset=dataset,
        name="question",
        data_type="text",
        source=SourceChoices.OTHERS.value,
    )
    score = Column.objects.create(
        dataset=dataset,
        name="score",
        data_type="integer",
        source=SourceChoices.OTHERS.value,
    )
    dataset.column_order = [str(question.id), str(score.id)]
    dataset.save(update_fields=["column_order"])
    return dataset, question, score


def _row(dataset, cells, order=0):
    row = Row.objects.create(dataset=dataset, order=order)
    for column, value in cells.items():
        Cell.objects.create(
            dataset=dataset,
            row=row,
            column=column,
            value=encode_value(value, column.data_type),
        )
    return row


@pytest.fixture
def other_tenant(db):
    organization = Organization.objects.create(name="Other Organization")
    workspace = Workspace.no_workspace_objects.create(
        name="Other Workspace", organization=organization, is_default=True
    )
    return organization, workspace


@pytest.mark.django_db
def test_reference_rows_are_read_with_their_typed_values(user, organization, workspace):
    dataset, question, score = _dataset(organization, workspace, user)
    row = _row(dataset, {question: "How do I reset?", score: 4})

    found = sources.selected_rows(dataset, writable_columns(dataset), [str(row.id)])

    assert found == [
        {"row_id": str(row.id), "values": {"question": "How do I reset?", "score": 4}}
    ]


@pytest.mark.django_db
def test_reference_rows_of_another_dataset_are_not_found(user, organization, workspace):
    dataset, question, _score = _dataset(organization, workspace, user)
    other, other_question, _ = _dataset(organization, workspace, user, name="Other")
    foreign = _row(other, {other_question: "not yours"})

    with pytest.raises(NotFound):
        sources.selected_rows(dataset, writable_columns(dataset), [str(foreign.id)])


@pytest.mark.django_db
def test_a_knowledge_base_of_another_organization_is_not_found(
    user, organization, workspace, other_tenant
):
    other_org, other_ws = other_tenant
    foreign = KnowledgeBaseFile.no_workspace_objects.create(
        name="Foreign",
        organization=other_org,
        workspace=other_ws,
        status=StatusType.COMPLETED.value,
    )
    dataset, _question, _score = _dataset(organization, workspace, user)
    request = _request(user, organization, workspace)

    assert not scoped_knowledge_base_queryset(request).filter(id=foreign.id).exists()
    with pytest.raises(NotFound):
        sources.generation_sources(
            request, dataset, writable_columns(dataset), {"kb_id": str(foreign.id)}
        )


@pytest.mark.django_db
def test_a_knowledge_base_still_indexing_is_refused(user, organization, workspace):
    kb = KnowledgeBaseFile.no_workspace_objects.create(
        name="Docs",
        organization=organization,
        workspace=workspace,
        status=StatusType.PROCESSING.value,
    )
    dataset, _question, _score = _dataset(organization, workspace, user)
    request = _request(user, organization, workspace)

    assert scoped_knowledge_base_queryset(request).filter(id=kb.id).exists()
    with pytest.raises(ValidationError):
        sources.generation_sources(
            request, dataset, writable_columns(dataset), {"kb_id": str(kb.id)}
        )


@pytest.mark.django_db
def test_no_organization_reads_no_knowledge_base(user, organization, workspace):
    KnowledgeBaseFile.no_workspace_objects.create(
        name="Docs", organization=organization, workspace=workspace
    )

    assert not scoped_knowledge_base_queryset(_request(user, None, None)).exists()


def test_a_citation_that_names_no_passage_is_refused():
    passages = {"passages": [{"text": "Reset in settings.", "citation": "kb:1"}]}

    sources.validate_citations(
        [{"context": "Reset in settings.", "citation": "kb:1"}], passages
    )
    with pytest.raises(GenerationOutputError):
        sources.validate_citations(
            [{"context": "Made up.", "citation": "kb:1"}], passages
        )


def test_knowledge_base_generation_needs_context_and_citation_columns():
    columns = [{"name": "question", "data_type": "text"}]

    with pytest.raises(ValidationError):
        sources.source_config({"kb_id": "k", "columns": columns})


def _vector_db(monkeypatch, rows):
    db = Mock()
    db.execute_read.return_value = rows
    monkeypatch.setattr(
        "agentic_eval.core.database.tdb_vector.TrajectDBVectorDB", lambda: db
    )
    return db


def test_passages_come_only_from_the_knowledge_bases_own_files(monkeypatch):
    kb = SimpleNamespace(id="kb-1", organization_id="org-1")
    db = _vector_db(monkeypatch, [("org-1", "file-9", "c1", "Other file")])

    with pytest.raises(ValidationError):
        sources.indexed_passages(kb, ["file-1"])
    db.close.assert_called_once()
    query, params = db.execute_read.call_args.args
    assert "file_id IN {files:Array(String)}" in query
    assert params["files"] == ["file-1"]


def test_passages_read_only_the_values_they_use(monkeypatch):
    """The chunk text is stored twice in metadata; reading the whole arrays
    doubled the bytes and overflowed the read limit for CJK passages."""
    kb = SimpleNamespace(id="kb-1", organization_id="org-1")
    db = _vector_db(monkeypatch, [("org-1", "file-1", "c1", "Reset in settings.")])

    found = sources.indexed_passages(kb, ["file-1"])

    assert found == [
        {"text": "Reset in settings.", "citation": "kb:kb-1/file:file-1/chunk:c1"}
    ]
    query = db.execute_read.call_args.args[0]
    assert "SELECT metadata.key" not in query
    assert "chunk_text" in query and "organization_id" in query


@pytest.mark.django_db
def test_a_knowledge_base_built_from_dataset_rows_gives_passages(
    monkeypatch, user, organization, workspace
):
    """A knowledge base made From dataset has no files; its chunks carry the
    source row id as file_id."""
    kb = KnowledgeBaseFile.no_workspace_objects.create(
        name="From rows",
        organization=organization,
        workspace=workspace,
        status=StatusType.COMPLETED.value,
    )
    dataset, _question, _score = _dataset(organization, workspace, user)
    db = _vector_db(
        monkeypatch,
        [(str(organization.id), "row-7", "row-7_0_0", "Reset in settings.")],
    )

    found = sources.generation_sources(
        _request(user, organization, workspace),
        dataset,
        writable_columns(dataset),
        {"kb_id": str(kb.id)},
    )

    assert found["passages"] == [
        {
            "text": "Reset in settings.",
            "citation": f"kb:{kb.id}/file:row-7/chunk:row-7_0_0",
        }
    ]
    query, params = db.execute_read.call_args.args
    assert "IN %(files)s" not in query
    assert "files" not in params


@pytest.mark.django_db
def test_long_multibyte_passages_are_kept_within_the_byte_budget(
    monkeypatch, user, organization, workspace
):
    kb = KnowledgeBaseFile.no_workspace_objects.create(
        name="CJK",
        organization=organization,
        workspace=workspace,
        status=StatusType.COMPLETED.value,
    )
    dataset, _question, _score = _dataset(organization, workspace, user)
    # 20 full 800-character chunks are 2400 UTF-8 bytes each; with their
    # citations they are over the 50,000-byte budget.
    file_id = str(uuid.uuid4())
    passages = [
        {
            "text": "知" * 800,
            "citation": f"kb:{kb.id}/file:{file_id}/chunk:{file_id}_0_{i}",
        }
        for i in range(sources.MAX_PASSAGES)
    ]
    assert len(json.dumps(passages, ensure_ascii=False).encode()) > 50_000
    monkeypatch.setattr(sources, "indexed_passages", lambda _kb, _f: list(passages))

    found = sources.generation_sources(
        _request(user, organization, workspace),
        dataset,
        writable_columns(dataset),
        {"kb_id": str(kb.id)},
    )

    kept = found["passages"]
    assert 0 < len(kept) < sources.MAX_PASSAGES
    assert kept == passages[: len(kept)]
    encoded = json.dumps(found, ensure_ascii=False).encode()
    assert len(encoded) <= sources.MAX_SOURCE_BYTES
