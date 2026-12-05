"""Knowledge base scope on the synthetic dataset paths.

A ``kb_id`` sent to the synthetic create, config and add-rows endpoints must
name a knowledge base that the caller's organization and workspace can see.
A knowledge base of another organization, one in a workspace the caller cannot
see, or a deleted one gets the same response as an unknown id, before any save
or task dispatch. ``KBIndexer.get_subset_kb_id`` and the generation task apply
the same rule before reading chunks.
"""

import uuid
from types import SimpleNamespace

import pytest
from rest_framework import status

from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from model_hub.models.choices import DataTypeChoices, SourceChoices, StatusType
from model_hub.models.develop_dataset import (
    Cell,
    Column,
    Dataset,
    KnowledgeBaseFile,
    Row,
)
from model_hub.tasks.develop_dataset import create_synthetic_dataset
from model_hub.utils.kb_indexer import KBIndexer

CREATE_MODULE = "model_hub.views.datasets.create.synthetic"
ADD_ROWS_MODULE = "model_hub.views.datasets.add_rows.synthetic"
TASK_MODULE = "model_hub.tasks.develop_dataset"
INDEXER_MODULE = "model_hub.utils.kb_indexer"

CREATE_URL = "/model-hub/develops/create-synthetic-dataset/"
NOT_FOUND_MESSAGE = "Knowledge base not found."

REFUSED_KB_KINDS = ["other_organization", "other_workspace", "deleted"]


class _SuccessfulResourceCallLog:
    status = "created"

    def save(self):
        return None


class _StubTaskManager:
    def start_task(self, dataset_id):
        return "synthetic-request"

    def operation_regenerate_key(self, dataset_id, op="add"):
        return None


def _patch_usage(monkeypatch, module_path):
    calls = []

    def record_usage(*args, **kwargs):
        calls.append((args, kwargs))
        return _SuccessfulResourceCallLog()

    monkeypatch.setattr(
        f"{module_path}.log_and_deduct_cost_for_resource_request",
        record_usage,
    )
    return calls


def _record_dispatch(monkeypatch, module_path, *task_names):
    queued = []

    def recorder(task_name):
        def record(*args, **kwargs):
            queued.append((task_name, args, kwargs))

        return record

    for task_name in task_names:
        monkeypatch.setattr(f"{module_path}.{task_name}.delay", recorder(task_name))
    return queued


def _create_payload(name, kb_id=None, regenerate=None):
    payload = {
        "num_rows": 10,
        "columns": [
            {
                "name": "answer",
                "data_type": "text",
                "description": "Answer",
                "property": "answer",
            }
        ],
        "dataset": {
            "name": name,
            "description": "Dataset",
            "objective": "Generate rows",
            "patterns": "",
        },
    }
    if kb_id is not None:
        payload["kb_id"] = kb_id
    if regenerate is not None:
        payload["regenerate"] = regenerate
    return payload


def _add_rows_payload(kb_id):
    return {
        "num_rows": 10,
        "fill_existing_rows": False,
        "columns": [
            {
                "name": "answer",
                "data_type": "text",
                "description": "Answer",
                "skip": False,
                "is_new": False,
                "property": "answer",
            }
        ],
        "dataset": {
            "description": "Dataset",
            "objective": "Generate rows",
            "patterns": "",
        },
        "kb_id": kb_id,
    }


def _create_kb(organization, workspace, name, deleted=False):
    return KnowledgeBaseFile.no_workspace_objects.create(
        name=name,
        organization=organization,
        workspace=workspace,
        status=StatusType.COMPLETED.value,
        created_by="Test User",
        size=12,
        deleted=deleted,
    )


def _refused_kb_id(kind, organization, user):
    """Return the id of a knowledge base the caller must not be able to use."""
    if kind == "other_organization":
        other_organization = Organization.objects.create(
            name="Synthetic KB Other Organization"
        )
        return str(_create_kb(other_organization, None, "other-org-kb").id)
    if kind == "other_workspace":
        hidden_workspace = Workspace.objects.create(
            name="Synthetic KB Hidden Workspace",
            organization=organization,
            created_by=user,
        )
        return str(_create_kb(organization, hidden_workspace, "hidden-kb").id)
    if kind == "deleted":
        return str(_create_kb(organization, None, "deleted-kb", deleted=True).id)
    raise AssertionError(f"unknown kind {kind}")


def _dataset_state(dataset):
    dataset.refresh_from_db()
    return (
        dataset.synthetic_dataset_config,
        Row.objects.filter(dataset=dataset, deleted=False).count(),
        Column.objects.filter(dataset=dataset, deleted=False).count(),
        Cell.objects.filter(dataset=dataset, deleted=False).count(),
    )


@pytest.fixture
def own_kb(organization, workspace):
    return _create_kb(organization, workspace, "own-kb")


@pytest.fixture
def synthetic_dataset(organization, workspace, user):
    dataset = Dataset.objects.create(
        name="KB Scope Synthetic Dataset",
        organization=organization,
        workspace=workspace,
        user=user,
        synthetic_dataset_config=_create_payload("KB Scope Synthetic Dataset"),
        column_order=[],
        column_config={},
    )
    column = Column.objects.create(
        name="answer",
        dataset=dataset,
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.OTHERS.value,
    )
    dataset.column_order = [str(column.id)]
    dataset.column_config = {str(column.id): {"is_visible": True, "is_frozen": None}}
    dataset.save(update_fields=["column_order", "column_config"])
    row = Row.objects.create(dataset=dataset, order=0)
    Cell.objects.create(dataset=dataset, column=column, row=row, value="keep")
    return dataset


@pytest.fixture
def create_view_ready(monkeypatch):
    """Patch the create view's plan gate, usage and task dispatch."""
    pytest.importorskip("ee.agenthub.synthetic_data_agent.synthetic_data_agent")
    pytest.importorskip("ee.usage.services.entitlements")
    monkeypatch.setattr(
        "ee.usage.services.entitlements.Entitlements.check_feature",
        lambda *args, **kwargs: SimpleNamespace(allowed=True, reason=""),
    )
    monkeypatch.setattr(f"{CREATE_MODULE}.SyntheticTaskManager", _StubTaskManager)
    usage_calls = _patch_usage(monkeypatch, CREATE_MODULE)
    queued = _record_dispatch(monkeypatch, CREATE_MODULE, "create_synthetic_dataset")
    return SimpleNamespace(usage_calls=usage_calls, queued=queued)


@pytest.fixture
def config_view_ready(monkeypatch):
    monkeypatch.setattr(f"{CREATE_MODULE}.SyntheticTaskManager", _StubTaskManager)
    usage_calls = _patch_usage(monkeypatch, CREATE_MODULE)
    queued = _record_dispatch(
        monkeypatch,
        CREATE_MODULE,
        "create_synthetic_dataset",
        "generate_new_rows",
        "generate_new_columns",
    )
    return SimpleNamespace(usage_calls=usage_calls, queued=queued)


# --------------------------------------------------------------------------
# POST create-synthetic-dataset
# --------------------------------------------------------------------------


@pytest.mark.django_db
@pytest.mark.parametrize("kind", REFUSED_KB_KINDS)
def test_create_refuses_kb_outside_scope_like_unknown_id(
    auth_client, organization, user, create_view_ready, kind
):
    name = f"KB Scope Create {kind}"
    unknown = auth_client.post(
        CREATE_URL, _create_payload(name, kb_id=str(uuid.uuid4())), format="json"
    )
    refused = auth_client.post(
        CREATE_URL,
        _create_payload(name, kb_id=_refused_kb_id(kind, organization, user)),
        format="json",
    )

    assert unknown.status_code == status.HTTP_400_BAD_REQUEST
    assert NOT_FOUND_MESSAGE in str(unknown.json())
    assert refused.status_code == unknown.status_code
    assert refused.json() == unknown.json()
    assert not Dataset.no_workspace_objects.filter(name=name).exists()
    assert create_view_ready.usage_calls == []
    assert create_view_ready.queued == []


@pytest.mark.django_db
def test_create_accepts_own_kb_and_dispatches(auth_client, own_kb, create_view_ready):
    name = "KB Scope Create Own"

    response = auth_client.post(
        CREATE_URL, _create_payload(name, kb_id=str(own_kb.id)), format="json"
    )

    assert response.status_code == status.HTTP_200_OK, response.json()
    dataset = Dataset.no_workspace_objects.get(name=name)
    assert dataset.synthetic_dataset_config["kb_id"] == str(own_kb.id)
    assert len(create_view_ready.queued) == 1
    task_name, _, kwargs = create_view_ready.queued[0]
    assert task_name == "create_synthetic_dataset"
    assert str(kwargs["validated_data"]["kb_id"]) == str(own_kb.id)


# --------------------------------------------------------------------------
# PUT update-synthetic-config
# --------------------------------------------------------------------------


@pytest.mark.django_db
@pytest.mark.parametrize("regenerate", [True, False])
@pytest.mark.parametrize("kind", REFUSED_KB_KINDS)
def test_config_refuses_kb_outside_scope_like_unknown_id(
    auth_client,
    organization,
    user,
    synthetic_dataset,
    config_view_ready,
    kind,
    regenerate,
):
    url = f"/model-hub/develops/{synthetic_dataset.id}/update-synthetic-config/"
    before = _dataset_state(synthetic_dataset)
    payload_name = synthetic_dataset.name

    unknown = auth_client.put(
        url,
        _create_payload(payload_name, kb_id=str(uuid.uuid4()), regenerate=regenerate),
        format="json",
    )
    refused = auth_client.put(
        url,
        _create_payload(
            payload_name,
            kb_id=_refused_kb_id(kind, organization, user),
            regenerate=regenerate,
        ),
        format="json",
    )

    assert unknown.status_code == status.HTTP_404_NOT_FOUND
    assert NOT_FOUND_MESSAGE in str(unknown.json())
    assert refused.status_code == unknown.status_code
    assert refused.json() == unknown.json()
    assert _dataset_state(synthetic_dataset) == before
    assert config_view_ready.usage_calls == []
    assert config_view_ready.queued == []


@pytest.mark.django_db
def test_config_regenerate_accepts_own_kb_and_dispatches(
    auth_client, own_kb, synthetic_dataset, config_view_ready
):
    response = auth_client.put(
        f"/model-hub/develops/{synthetic_dataset.id}/update-synthetic-config/",
        _create_payload(synthetic_dataset.name, kb_id=str(own_kb.id), regenerate=True),
        format="json",
    )

    assert response.status_code == status.HTTP_200_OK, response.json()
    synthetic_dataset.refresh_from_db()
    assert synthetic_dataset.synthetic_dataset_config["kb_id"] == str(own_kb.id)
    queued_names = [name for name, _, _ in config_view_ready.queued]
    assert queued_names == ["create_synthetic_dataset"]


# --------------------------------------------------------------------------
# POST add_synthetic_data
# --------------------------------------------------------------------------


@pytest.mark.django_db
@pytest.mark.parametrize("kind", REFUSED_KB_KINDS)
def test_add_rows_refuses_kb_outside_scope_like_unknown_id(
    auth_client, organization, user, synthetic_dataset, monkeypatch, kind
):
    queued = _record_dispatch(
        monkeypatch, ADD_ROWS_MODULE, "generate_new_rows", "generate_new_columns"
    )
    url = f"/model-hub/develops/{synthetic_dataset.id}/add_synthetic_data/"
    before = _dataset_state(synthetic_dataset)

    unknown = auth_client.post(url, _add_rows_payload(str(uuid.uuid4())), format="json")
    refused = auth_client.post(
        url,
        _add_rows_payload(_refused_kb_id(kind, organization, user)),
        format="json",
    )

    assert unknown.status_code == status.HTTP_404_NOT_FOUND
    assert NOT_FOUND_MESSAGE in str(unknown.json())
    assert refused.status_code == unknown.status_code
    assert refused.json() == unknown.json()
    assert _dataset_state(synthetic_dataset) == before
    assert queued == []


@pytest.mark.django_db
def test_add_rows_accepts_own_kb_and_dispatches(
    auth_client, own_kb, synthetic_dataset, monkeypatch
):
    queued = _record_dispatch(
        monkeypatch, ADD_ROWS_MODULE, "generate_new_rows", "generate_new_columns"
    )

    response = auth_client.post(
        f"/model-hub/develops/{synthetic_dataset.id}/add_synthetic_data/",
        _add_rows_payload(str(own_kb.id)),
        format="json",
    )

    assert response.status_code == status.HTTP_200_OK, response.json()
    assert [name for name, _, _ in queued] == ["generate_new_rows"]


# --------------------------------------------------------------------------
# KBIndexer.get_subset_kb_id
# --------------------------------------------------------------------------


@pytest.fixture
def indexer_with_mock_store(mocker):
    embedding_manager = mocker.MagicMock()
    embedding_manager.get_relevant_chunks.return_value = ["chunk-1"]
    mocker.patch(f"{INDEXER_MODULE}.EmbeddingManager", return_value=embedding_manager)
    mocker.patch(f"{INDEXER_MODULE}.get_storage_client")
    return KBIndexer(), embedding_manager


@pytest.mark.django_db
@pytest.mark.parametrize("kind", REFUSED_KB_KINDS)
def test_get_subset_kb_id_returns_nothing_outside_scope(
    organization, user, workspace, indexer_with_mock_store, kind
):
    indexer, embedding_manager = indexer_with_mock_store
    kb_id = _refused_kb_id(kind, organization, user)

    result = indexer.get_subset_kb_id(
        "query", kb_id, organization_id=organization.id, workspace=workspace
    )

    assert result == []
    embedding_manager.get_relevant_chunks.assert_not_called()


@pytest.mark.django_db
def test_get_subset_kb_id_returns_nothing_without_organization(
    own_kb, indexer_with_mock_store
):
    indexer, embedding_manager = indexer_with_mock_store

    assert indexer.get_subset_kb_id("query", str(own_kb.id), organization_id=None) == []
    embedding_manager.get_relevant_chunks.assert_not_called()


@pytest.mark.django_db
def test_get_subset_kb_id_reads_own_kb_filtered_by_organization(
    organization, workspace, own_kb, indexer_with_mock_store
):
    indexer, embedding_manager = indexer_with_mock_store

    result = indexer.get_subset_kb_id(
        "query", str(own_kb.id), organization_id=organization.id, workspace=workspace
    )

    assert result == ["chunk-1"]
    kwargs = embedding_manager.get_relevant_chunks.call_args.kwargs
    assert kwargs["eval_id"] == str(own_kb.id)
    assert kwargs["filter_by"] == {"organization_id": str(organization.id)}


# --------------------------------------------------------------------------
# create_synthetic_dataset task
# --------------------------------------------------------------------------


@pytest.fixture
def task_ready(monkeypatch, mocker):
    """Stub the agent so the task stops right after building its payload."""
    payloads = []

    class _CapturingAgent:
        def __init__(self, *args, **kwargs):
            pass

        def generate_and_validate(self, payload):
            payloads.append(payload)
            return None

        def should_continue(self):
            return False

    monkeypatch.setattr(f"{TASK_MODULE}.SyntheticDataAgent", _CapturingAgent)
    try:
        import ee.usage.services.metering as metering
    except ImportError:
        metering = None
    if metering is not None:
        monkeypatch.setattr(
            metering,
            "check_usage",
            lambda *args, **kwargs: SimpleNamespace(allowed=True, reason=None),
        )
    indexer_cls = mocker.patch(f"{TASK_MODULE}.KBIndexer")
    indexer_cls.return_value.get_subset_kb_id.return_value = ["chunk-1"]
    return SimpleNamespace(payloads=payloads, indexer_cls=indexer_cls)


@pytest.mark.django_db
@pytest.mark.parametrize("kind", REFUSED_KB_KINDS)
def test_task_skips_kb_step_for_stored_kb_outside_scope(
    organization, user, synthetic_dataset, task_ready, kind
):
    kb_id = _refused_kb_id(kind, organization, user)

    create_synthetic_dataset._original_func(
        validated_data=_create_payload(synthetic_dataset.name, kb_id=kb_id),
        dataset_id=synthetic_dataset.id,
        organization_id=organization.id,
        creating_synthetic_dataset=True,
        request_uuid="synthetic-request",
    )

    task_ready.indexer_cls.assert_not_called()
    assert len(task_ready.payloads) == 1
    assert "knowledge_base" not in task_ready.payloads[0]


@pytest.mark.django_db
def test_task_reads_own_kb_with_dataset_organization(
    organization, workspace, own_kb, synthetic_dataset, task_ready
):
    create_synthetic_dataset._original_func(
        validated_data=_create_payload(synthetic_dataset.name, kb_id=str(own_kb.id)),
        dataset_id=synthetic_dataset.id,
        organization_id=organization.id,
        creating_synthetic_dataset=True,
        request_uuid="synthetic-request",
    )

    get_subset = task_ready.indexer_cls.return_value.get_subset_kb_id
    get_subset.assert_called_once()
    kwargs = get_subset.call_args.kwargs
    assert kwargs["organization_id"] == synthetic_dataset.organization_id
    assert kwargs["workspace"] == workspace
    assert task_ready.payloads[0]["knowledge_base"]["doc_ids"] == ["chunk-1"]
