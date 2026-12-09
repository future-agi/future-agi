"""Claim proofs for real Hugging Face revision requests; no external Hub calls."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from model_hub.tests.network_isolation import no_external_lookups  # noqa: F401

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("no_external_lookups")]

CONFIG_URL = "/model-hub/develops/get-huggingface-dataset-config/"
CREATE_URL = "/model-hub/develops/create-dataset-from-huggingface/"
CREATE_MODULE = "model_hub.views.datasets.create.huggingface"
ADD_MODULE = "model_hub.views.datasets.add_rows.huggingface"
REPO = "fixture/claim-revision"
COMMIT = "a" * 40


def _add_url(dataset):
    return f"/model-hub/develops/{dataset.id}/add_rows_from_huggingface/"


def _body():
    return {
        "huggingface_dataset_name": REPO,
        "huggingface_dataset_config": "default",
        "huggingface_dataset_split": "train",
        "revision": "v2",
        "num_rows": 50,
    }


def _records():
    # Unscoped reads make a refused request's cross-workspace writes visible.
    return {
        model.__name__: list(model.no_workspace_objects.order_by("id").values())
        for model in (Dataset, Column, Row, Cell)
    }


@pytest.fixture
def hf_boundary(monkeypatch):
    """Keep real serializers, import_revision, scoping and database writes.

    Follow test_dataset_huggingface_api's local preview/activity boundaries;
    stub only metadata resolution, preview, optional billing and dispatch.
    """
    metadata = Mock(
        return_value={
            "revision": COMMIT,
            "splits": {"default": ["train"]},
            "num_rows": {"default": {"train": 2}},
        }
    )
    preview = Mock(
        return_value={"features": [{"name": "text", "type": {"dtype": "string"}}]}
    )
    activity = Mock(return_value="claim-import-activity")
    monkeypatch.setattr(f"{CREATE_MODULE}.revision_info", metadata)
    monkeypatch.setattr(
        "model_hub.services.huggingface_revision.revision_info", metadata
    )
    for module in (CREATE_MODULE, ADD_MODULE):
        monkeypatch.setattr(f"{module}.huggingface_import_available", lambda: True)
        monkeypatch.setattr(f"{module}.load_hf_dataset_with_retries", preview)
        monkeypatch.setattr(f"{module}.log_and_deduct_cost_for_resource_request", None)
    monkeypatch.setattr("tfc.temporal.drop_in.start_activity", activity)
    return SimpleNamespace(metadata=metadata, preview=preview, activity=activity)


@pytest.fixture
def target(organization, workspace, user):
    return Dataset.no_workspace_objects.create(
        name="Claim revision append target",
        organization=organization,
        workspace=workspace,
        user=user,
        column_order=[],
        column_config={},
    )


@pytest.mark.parametrize("wire_format", ["json", "multipart"])
def test_revision_config_uses_request_organization(
    auth_client, organization, hf_boundary, wire_format
):
    before = _records()
    response = auth_client.post(
        CONFIG_URL, {"dataset_path": REPO, "revision": "v2"}, format=wire_format
    )

    assert response.status_code == 200, response.json()
    assert response.json()["result"]["dataset_info"] == (
        hf_boundary.metadata.return_value
    )
    hf_boundary.metadata.assert_called_once_with(REPO, organization.id, "v2")
    assert _records() == before
    hf_boundary.preview.assert_not_called()
    hf_boundary.activity.assert_not_called()


@pytest.mark.parametrize("operation", ["create", "add"])
def test_revision_import_pins_preview_and_worker_in_request_scope(
    auth_client, organization, workspace, user, target, hf_boundary, operation
):
    body = _body()
    if operation == "create":
        body.update(name="Claim revision created dataset", model_type="GenerativeLLM")
        url, wire_format = CREATE_URL, "multipart"
        first_order = 0
    else:
        Row.no_workspace_objects.create(dataset=target, order=4)
        url, wire_format = _add_url(target), "json"
        first_order = 5

    response = auth_client.post(url, body, format=wire_format)

    assert response.status_code == 200, response.json()
    dataset_id = (
        response.json()["result"]["dataset_id"] if operation == "create" else target.id
    )
    dataset = Dataset.no_workspace_objects.get(id=dataset_id)
    assert (dataset.organization_id, dataset.workspace_id, dataset.user_id) == (
        organization.id,
        workspace.id,
        user.id,
    )
    hf_boundary.metadata.assert_called_once_with(REPO, organization.id, "v2")
    hf_boundary.preview.assert_called_once_with(
        REPO, "default", "train", str(organization.id), streaming=False, revision=COMMIT
    )
    rows = list(Row.no_workspace_objects.filter(dataset=dataset).order_by("order"))
    imported = rows if operation == "create" else rows[1:]
    assert [row.order for row in rows] == (
        [0, 1] if operation == "create" else [4, 5, 6]
    )
    assert [row.order for row in imported] == [first_order, first_order + 1]
    column = Column.no_workspace_objects.get(dataset=dataset, name="text")
    assert dataset.column_order == [str(column.id)]
    hf_boundary.activity.assert_called_once_with(
        "process_huggingface_dataset_activity",
        args=(
            str(dataset.id),
            REPO,
            "default",
            "train",
            str(organization.id),
            2,
            [str(column.id)],
            {index: str(row.id) for index, row in enumerate(imported)},
            COMMIT,
        ),
        queue="tasks_l",
    )
    if operation == "add":
        assert response.json()["result"]["message"] == "2 Row(s) imported Succesfully"


@pytest.mark.parametrize("operation", ["config", "create", "add"])
def test_unknown_revision_is_an_error_without_writes(
    auth_client, target, hf_boundary, operation
):
    hf_boundary.metadata.side_effect = ValueError("Unknown fixture revision")
    body = _body()
    if operation == "config":
        url, body = CONFIG_URL, {"dataset_path": REPO, "revision": "missing"}
    elif operation == "create":
        url = CREATE_URL
        body.update(name="Rejected revision dataset", model_type="GenerativeLLM")
    else:
        url = _add_url(target)
    before = _records()

    response = auth_client.post(url, body, format="json")

    assert response.status_code == 400, response.json()
    assert response.json()["status"] is False
    assert _records() == before
    hf_boundary.metadata.assert_called_once()
    hf_boundary.preview.assert_not_called()
    hf_boundary.activity.assert_not_called()


@pytest.mark.parametrize("operation", ["config", "create"])
@pytest.mark.parametrize("field", ["organization", "workspace"])
def test_revision_requests_refuse_body_scope_overrides(
    auth_client, user, hf_boundary, operation, field
):
    foreign = Organization.objects.create(name="Claim foreign scope")
    foreign_workspace = Workspace.no_workspace_objects.create(
        name="Claim foreign workspace",
        organization=foreign,
        created_by=user,
        is_default=True,
    )
    body = {"dataset_path": REPO, "revision": "v2"}
    url = CONFIG_URL
    if operation == "create":
        url, body = CREATE_URL, _body()
        body.update(name="Rejected scope dataset", model_type="GenerativeLLM")
    body[field] = str(foreign.id if field == "organization" else foreign_workspace.id)
    before = _records()

    response = auth_client.post(url, body, format="json")

    assert response.status_code == 400, response.json()
    assert _records() == before
    hf_boundary.metadata.assert_not_called()
    hf_boundary.preview.assert_not_called()
    hf_boundary.activity.assert_not_called()


@pytest.mark.parametrize("scope", ["foreign-default", "foreign-legacy", "sibling"])
def test_revision_append_refuses_foreign_scope_before_resolution_or_writes(
    auth_client, organization, user, hf_boundary, scope, monkeypatch
):
    owner = (
        organization
        if scope == "sibling"
        else Organization.objects.create(name="Claim foreign dataset owner")
    )
    destination_workspace = None
    if scope != "foreign-legacy":
        destination_workspace = Workspace.no_workspace_objects.create(
            name="Claim inaccessible workspace",
            organization=owner,
            created_by=user,
            is_default=scope == "foreign-default",
        )
    dataset = Dataset.no_workspace_objects.create(
        name="Claim inaccessible dataset",
        organization=owner,
        workspace=destination_workspace,
        user=user if scope == "sibling" else None,
        column_order=[],
        column_config={},
    )
    Row.no_workspace_objects.create(dataset=dataset, order=0)
    usage = Mock(side_effect=AssertionError("Refused imports must not charge"))
    monkeypatch.setattr(f"{ADD_MODULE}.log_and_deduct_cost_for_resource_request", usage)
    before = _records()

    response = auth_client.post(_add_url(dataset), _body(), format="json")

    assert response.status_code == 404, response.json()
    assert _records() == before
    hf_boundary.metadata.assert_not_called()
    hf_boundary.preview.assert_not_called()
    hf_boundary.activity.assert_not_called()
    usage.assert_not_called()
