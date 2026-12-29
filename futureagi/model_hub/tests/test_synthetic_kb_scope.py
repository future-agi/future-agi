"""Synthetic data uses only knowledge bases the caller's workspace can use.

Covers the config update, regenerate and add-rows endpoints, and the queued
synthetic dataset job, which checks the selection again against the dataset's
stored organization and workspace before it starts.
"""

import uuid
from types import SimpleNamespace
from unittest.mock import Mock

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
from model_hub.services.knowledge_base_scope import (
    KnowledgeBaseUnavailable,
    resolve_scoped_knowledge_base,
)
from model_hub.tasks import develop_dataset
from model_hub.tests.test_dataset_creation_import_api import (
    _patch_usage,
    _synthetic_add_rows_payload,
    _synthetic_create_payload,
)

pytestmark = pytest.mark.django_db

CREATE_VIEWS = "model_hub.views.datasets.create.synthetic"
ADD_ROWS_VIEWS = "model_hub.views.datasets.add_rows.synthetic"
UNKNOWN_KB_ID = uuid.UUID("5f0c4a52-7d43-4c1e-9a77-2b8d6e0f3a19")

UNUSABLE = ["foreign_org", "foreign_workspace", "deleted", "unknown"]
USABLE = ["own", "own_legacy"]


class _Stop(Exception):
    """Ends a synthetic job once its knowledge base step has run."""


@pytest.fixture
def knowledge_bases(organization, workspace, user):
    """Knowledge bases the default test workspace can and cannot use."""
    other_organization = Organization.objects.create(name="Other KB Organization")
    other_workspace = Workspace.objects.create(
        name="Other KB Workspace",
        organization=organization,
        created_by=user,
    )

    def make(name, **fields):
        # Indexed, so only the scope rule decides whether it can be used.
        return KnowledgeBaseFile.no_workspace_objects.create(
            name=name,
            created_by="Test User",
            status=StatusType.COMPLETED.value,
            **fields,
        )

    kbs = {
        "own": make("Own KB", organization=organization, workspace=workspace),
        "own_legacy": make(
            "Own Legacy KB", organization=organization, workspace=workspace
        ),
        "foreign_org": make("Other Org KB", organization=other_organization),
        "foreign_workspace": make(
            "Other Workspace KB",
            organization=organization,
            workspace=other_workspace,
        ),
        "deleted": make("Deleted KB", organization=organization, workspace=workspace),
        "unknown": SimpleNamespace(pk=UNKNOWN_KB_ID),
    }
    # Saving fills an empty workspace from the test context, so clear it after.
    legacy, deleted = kbs["own_legacy"], kbs["deleted"]
    KnowledgeBaseFile.no_workspace_objects.filter(pk=legacy.pk).update(workspace=None)
    KnowledgeBaseFile.no_workspace_objects.filter(pk=deleted.pk).update(deleted=True)
    kbs["foreign_org"].refresh_from_db()
    assert kbs["foreign_org"].workspace_id is None
    return kbs


@pytest.fixture
def synthetic_dataset(organization, workspace, user, knowledge_bases):
    """A synthetic dataset with one row, saved with the workspace's own KB."""
    config = _synthetic_create_payload("KB Scope Synthetic Dataset")
    config["kb_id"] = str(knowledge_bases["own"].pk)
    dataset = Dataset.no_workspace_objects.create(
        name="KB Scope Synthetic Dataset",
        organization=organization,
        workspace=workspace,
        user=user,
        synthetic_dataset_config=config,
        column_order=[],
        column_config={},
    )
    column = Column.no_workspace_objects.create(
        name="answer",
        dataset=dataset,
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.OTHERS.value,
    )
    dataset.column_order = [str(column.id)]
    dataset.column_config = {str(column.id): {"is_visible": True, "is_frozen": None}}
    dataset.save(update_fields=["column_order", "column_config"])
    row = Row.no_workspace_objects.create(dataset=dataset, order=0)
    Cell.no_workspace_objects.create(
        dataset=dataset, column=column, row=row, value="keep"
    )
    return dataset


def _record_side_effects(monkeypatch):
    """Record usage charges, queued jobs and synthetic task state changes."""
    usage_calls = _patch_usage(monkeypatch, CREATE_VIEWS)
    task_manager = Mock()
    monkeypatch.setenv("OPENAI_API_KEY", "test-synthetic-openai-key")
    monkeypatch.setattr(f"{CREATE_VIEWS}.SyntheticTaskManager", task_manager)
    queued = []

    def record(name):
        return lambda *args, **kwargs: queued.append(name)

    monkeypatch.setattr(
        f"{CREATE_VIEWS}.create_synthetic_dataset.apply_async", record("create")
    )
    monkeypatch.setattr(f"{CREATE_VIEWS}.generate_new_rows.delay", record("rows"))
    monkeypatch.setattr(f"{CREATE_VIEWS}.generate_new_columns.delay", record("cols"))
    monkeypatch.setattr(f"{ADD_ROWS_VIEWS}.generate_new_rows.delay", record("added"))
    monkeypatch.setattr(
        f"{ADD_ROWS_VIEWS}.generate_new_columns.delay", record("added_cols")
    )
    return usage_calls, queued, task_manager


def _snapshot(dataset):
    dataset.refresh_from_db()
    return (
        dataset.synthetic_dataset_config,
        Row.no_workspace_objects.filter(dataset=dataset).count(),
        Column.no_workspace_objects.filter(dataset=dataset).count(),
        Cell.no_workspace_objects.filter(dataset=dataset).count(),
    )


def _send(client, dataset, surface, kb_id):
    if surface == "add_rows":
        payload = _synthetic_add_rows_payload()
        payload["kb_id"] = str(kb_id)
        return client.post(
            f"/model-hub/develops/{dataset.id}/add_synthetic_data/",
            payload,
            format="json",
        )
    payload = _synthetic_create_payload(
        dataset.name, regenerate=surface == "regenerate"
    )
    payload["kb_id"] = str(kb_id)
    return client.put(
        f"/model-hub/develops/{dataset.id}/update-synthetic-config/",
        payload,
        format="json",
    )


@pytest.mark.parametrize("surface", ["update", "regenerate", "add_rows"])
@pytest.mark.parametrize("case", UNUSABLE)
def test_synthetic_edit_refuses_unusable_kb_before_any_change(
    auth_client, synthetic_dataset, knowledge_bases, monkeypatch, surface, case
):
    usage_calls, queued, task_manager = _record_side_effects(monkeypatch)
    before = _snapshot(synthetic_dataset)

    response = _send(auth_client, synthetic_dataset, surface, knowledge_bases[case].pk)

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert usage_calls == []
    assert queued == []
    task_manager.assert_not_called()
    assert _snapshot(synthetic_dataset) == before


@pytest.mark.parametrize("surface", ["update", "add_rows"])
@pytest.mark.parametrize("case", USABLE)
def test_synthetic_edit_accepts_workspace_kb(
    auth_client, synthetic_dataset, knowledge_bases, monkeypatch, surface, case
):
    _, queued, _ = _record_side_effects(monkeypatch)
    kb_id = knowledge_bases[case].pk

    response = _send(auth_client, synthetic_dataset, surface, kb_id)

    assert response.status_code == status.HTTP_200_OK, response.json()
    assert queued
    if surface == "update":
        synthetic_dataset.refresh_from_db()
        assert synthetic_dataset.synthetic_dataset_config["kb_id"] == str(kb_id)


def _run_job(dataset, organization, kb_id):
    payload = _synthetic_create_payload(dataset.name)
    payload["kb_id"] = str(kb_id)
    develop_dataset.create_synthetic_dataset._original_func(
        payload,
        str(dataset.id),
        str(organization.id),
        True,
        request_uuid="kb-scope-request",
    )


def _refuse_clients(monkeypatch):
    clients = Mock(side_effect=AssertionError("Unusable KB reached a client"))
    monkeypatch.setattr(develop_dataset, "SyntheticTaskManager", clients)
    monkeypatch.setattr(develop_dataset, "SyntheticDataAgent", clients)
    monkeypatch.setattr(develop_dataset, "KBIndexer", clients)
    return clients


@pytest.mark.parametrize("case", UNUSABLE)
def test_synthetic_job_refuses_unusable_kb_before_any_client(
    synthetic_dataset, organization, knowledge_bases, monkeypatch, case
):
    clients = _refuse_clients(monkeypatch)

    with pytest.raises(KnowledgeBaseUnavailable):
        _run_job(synthetic_dataset, organization, knowledge_bases[case].pk)

    clients.assert_not_called()


def test_synthetic_job_checks_the_dataset_workspace(
    synthetic_dataset, organization, user, knowledge_bases, monkeypatch
):
    # The test context stays on the default workspace, where the KB lives;
    # the job must use the dataset's own workspace instead.
    second_workspace = Workspace.objects.create(
        name="Second KB Workspace",
        organization=organization,
        created_by=user,
    )
    Dataset.no_workspace_objects.filter(pk=synthetic_dataset.pk).update(
        workspace=second_workspace
    )
    clients = _refuse_clients(monkeypatch)

    with pytest.raises(KnowledgeBaseUnavailable):
        _run_job(synthetic_dataset, organization, knowledge_bases["own"].pk)

    clients.assert_not_called()


@pytest.mark.parametrize("case", USABLE)
def test_synthetic_job_retrieves_from_workspace_kb(
    synthetic_dataset, organization, knowledge_bases, monkeypatch, case
):
    retrieved = []

    class Indexer:
        def get_subset_kb_id(self, query, kb_id, organization_id=None):
            retrieved.append((kb_id, organization_id))
            return []

    class Agent:
        def __init__(self, **kwargs):
            pass

        def generate_and_validate(self, payload):
            raise _Stop

    monkeypatch.setattr(develop_dataset, "SyntheticTaskManager", Mock())
    monkeypatch.setattr(develop_dataset, "SyntheticDataAgent", Agent)
    monkeypatch.setattr(develop_dataset, "KBIndexer", Indexer)
    monkeypatch.setattr(
        "ee.usage.services.metering.check_usage",
        lambda *args, **kwargs: SimpleNamespace(allowed=True, reason=""),
    )

    with pytest.raises(_Stop):
        _run_job(synthetic_dataset, organization, knowledge_bases[case].pk)

    assert retrieved == [(str(knowledge_bases[case].pk), str(organization.id))]


def test_inactive_workspace_cannot_use_kb(organization, workspace, knowledge_bases):
    Workspace.no_workspace_objects.filter(pk=workspace.pk).update(is_active=False)

    with pytest.raises(KnowledgeBaseUnavailable):
        resolve_scoped_knowledge_base(
            knowledge_bases["own"].pk,
            organization_id=organization.pk,
            workspace_id=workspace.pk,
        )


def test_kb_without_workspace_is_only_usable_from_the_default_workspace(
    organization, user, knowledge_bases
):
    second_workspace = Workspace.objects.create(
        name="Second KB Workspace",
        organization=organization,
        created_by=user,
    )

    with pytest.raises(KnowledgeBaseUnavailable):
        resolve_scoped_knowledge_base(
            knowledge_bases["own_legacy"].pk,
            organization_id=organization.pk,
            workspace_id=second_workspace.pk,
        )


def test_request_without_workspace_uses_default_workspace(
    organization, knowledge_bases
):
    from model_hub.services.knowledge_base_scope import resolve_request_knowledge_base

    req = SimpleNamespace(organization=organization, workspace=None)
    resolved = resolve_request_knowledge_base(knowledge_bases["own"].pk, req)
    assert resolved.pk == knowledge_bases["own"].pk

    resolved_legacy = resolve_request_knowledge_base(
        knowledge_bases["own_legacy"].pk, req
    )
    assert resolved_legacy.pk == knowledge_bases["own_legacy"].pk

    with pytest.raises(KnowledgeBaseUnavailable):
        resolve_request_knowledge_base(knowledge_bases["foreign_workspace"].pk, req)


def test_synthetic_job_with_dataset_without_workspace_uses_default_workspace(
    synthetic_dataset, organization, knowledge_bases, monkeypatch
):
    Dataset.no_workspace_objects.filter(pk=synthetic_dataset.pk).update(workspace=None)
    seen_payloads = []

    class Indexer:
        def get_subset_kb_id(self, query, kb_id, organization_id=None):
            return []

    class Agent:
        def __init__(self, **kwargs):
            pass

        def generate_and_validate(self, payload):
            seen_payloads.append(payload)
            raise _Stop

    monkeypatch.setattr(develop_dataset, "SyntheticTaskManager", Mock())
    monkeypatch.setattr(develop_dataset, "SyntheticDataAgent", Agent)
    monkeypatch.setattr(develop_dataset, "KBIndexer", Indexer)
    monkeypatch.setattr(
        "ee.usage.services.metering.check_usage",
        lambda *args, **kwargs: SimpleNamespace(allowed=True, reason=""),
    )

    with pytest.raises(_Stop):
        _run_job(synthetic_dataset, organization, knowledge_bases["own_legacy"].pk)

    assert len(seen_payloads) == 1
    assert "knowledge_base" not in seen_payloads[0]


def test_non_default_workspace_refuses_other_kb_same_as_unknown(
    organization, user, knowledge_bases
):
    from model_hub.services.knowledge_base_scope import resolve_request_knowledge_base

    second_workspace = Workspace.objects.create(
        name="Non-Default KB Workspace",
        organization=organization,
        created_by=user,
    )
    req = SimpleNamespace(organization=organization, workspace=second_workspace)

    with pytest.raises(KnowledgeBaseUnavailable) as refused_exc:
        resolve_request_knowledge_base(knowledge_bases["own"].pk, req)
    with pytest.raises(KnowledgeBaseUnavailable) as unknown_exc:
        resolve_request_knowledge_base(uuid.uuid4(), req)

    assert str(refused_exc.value) == str(unknown_exc.value)
