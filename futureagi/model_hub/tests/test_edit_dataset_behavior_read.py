"""edit_dataset_behavior: GET returns dataset details; PUT saves what the
Dataset settings dialog sends (name, description, tags)."""

import uuid

import pytest
from rest_framework import status

from accounts.models import Organization, User
from accounts.models.workspace import Workspace
from model_hub.models.develop_dataset import Dataset

pytestmark = pytest.mark.django_db


def _url(dataset_id):
    return f"/model-hub/develops/{dataset_id}/edit_dataset_behavior/"


def _make_dataset(workspace, **fields):
    return Dataset.no_workspace_objects.create(
        name=fields.pop("name", "Support tickets"),
        organization=workspace.organization,
        workspace=workspace,
        user=workspace.created_by,
        column_order=[],
        column_config={},
        **fields,
    )


def test_get_returns_dataset_details(auth_client, workspace):
    dataset = _make_dataset(
        workspace, description="Weekly export", tags=["prod", "support"]
    )

    response = auth_client.get(_url(dataset.id))

    assert response.status_code == status.HTTP_200_OK, response.data
    assert response.data["status"] is True
    assert response.data["result"] == {
        "id": str(dataset.id),
        "name": "Support tickets",
        "description": "Weekly export",
        "tags": ["prod", "support"],
    }


def test_get_defaults_empty_description_and_tags(auth_client, workspace):
    dataset = _make_dataset(workspace)

    response = auth_client.get(_url(dataset.id))

    assert response.status_code == status.HTTP_200_OK, response.data
    assert response.data["result"]["description"] == ""
    assert response.data["result"]["tags"] == []


def test_get_does_not_write(auth_client, workspace):
    dataset = _make_dataset(workspace)
    updated_at = dataset.updated_at

    auth_client.get(_url(dataset.id))

    dataset.refresh_from_db()
    assert dataset.updated_at == updated_at


def test_get_unknown_dataset_returns_404(auth_client):
    response = auth_client.get(_url(uuid.uuid4()))

    assert response.status_code == status.HTTP_404_NOT_FOUND


def test_get_deleted_dataset_returns_404(auth_client, workspace):
    dataset = _make_dataset(workspace, deleted=True)

    response = auth_client.get(_url(dataset.id))

    assert response.status_code == status.HTTP_404_NOT_FOUND


def test_get_dataset_in_other_workspace_returns_404(auth_client, user):
    other = Workspace.objects.create(
        organization=user.organization,
        created_by=user,
        name="Other",
        is_default=False,
    )
    dataset = _make_dataset(other)

    response = auth_client.get(_url(dataset.id))

    assert response.status_code == status.HTTP_404_NOT_FOUND


def test_get_dataset_in_other_org_returns_404(auth_client):
    org = Organization.objects.create(name="Second organization")
    owner = User.objects.create_user(
        organization=org, name="Second owner", email="second-owner@example.test"
    )
    foreign = Workspace.no_workspace_objects.create(
        organization=org, created_by=owner, name="Second workspace", is_default=True
    )
    dataset = _make_dataset(foreign)

    response = auth_client.get(_url(dataset.id))

    assert response.status_code == status.HTTP_404_NOT_FOUND


def test_get_requires_authentication(api_client, workspace):
    dataset = _make_dataset(workspace)

    response = api_client.get(_url(dataset.id))

    assert response.status_code in (
        status.HTTP_401_UNAUTHORIZED,
        status.HTTP_403_FORBIDDEN,
    )


def test_put_saves_description_and_tags(auth_client, workspace):
    dataset = _make_dataset(workspace)

    response = auth_client.put(
        _url(dataset.id),
        {
            "dataset_name": "Support tickets v2",
            "description": "Weekly export",
            "tags": ["prod", "support", "prod"],
        },
        format="json",
    )

    assert response.status_code == status.HTTP_200_OK, response.data
    details = auth_client.get(_url(dataset.id)).data["result"]
    assert details["name"] == "Support tickets v2"
    assert details["description"] == "Weekly export"
    assert details["tags"] == ["prod", "support"]


def test_put_clears_description_and_tags(auth_client, workspace):
    dataset = _make_dataset(workspace, description="Old", tags=["old"])

    response = auth_client.put(
        _url(dataset.id), {"description": "", "tags": []}, format="json"
    )

    assert response.status_code == status.HTTP_200_OK, response.data
    dataset.refresh_from_db()
    assert dataset.description == ""
    assert dataset.tags == []


def test_put_without_description_or_tags_keeps_them(auth_client, workspace):
    dataset = _make_dataset(workspace, description="Keep me", tags=["keep"])

    response = auth_client.put(
        _url(dataset.id), {"dataset_name": "Renamed"}, format="json"
    )

    assert response.status_code == status.HTTP_200_OK, response.data
    dataset.refresh_from_db()
    assert dataset.name == "Renamed"
    assert dataset.description == "Keep me"
    assert dataset.tags == ["keep"]


def _stored_config():
    return {
        "environment": {"image": "python:3.12-slim"},
        "environment_labels": ["canary"],
        "label_moves": [
            {
                "label": "canary",
                "kind": "environment",
                "from": None,
                "to": 1,
                "note": "First cut",
                "actor": "Member",
                "at": "2026-12-01T10:00:00+00:00",
            }
        ],
    }


def test_put_environment_labels_keeps_the_other_settings(auth_client, workspace):
    stored = {**_stored_config(), "dismiss_banner": True}
    dataset = _make_dataset(workspace, dataset_config=stored)

    response = auth_client.put(
        _url(dataset.id),
        {"dataset_config": {"environment_labels": ["canary", "preview", "canary"]}},
        format="json",
    )

    assert response.status_code == status.HTTP_200_OK, response.data
    dataset.refresh_from_db()
    assert dataset.dataset_config == {
        **stored,
        "environment_labels": ["canary", "preview"],
    }


def test_put_dismiss_banner_keeps_the_other_settings(auth_client, workspace):
    dataset = _make_dataset(workspace, dataset_config=_stored_config())

    response = auth_client.put(
        _url(dataset.id),
        {"dataset_config": {"dismiss_banner": True}},
        format="json",
    )

    assert response.status_code == status.HTTP_200_OK, response.data
    dataset.refresh_from_db()
    assert dataset.dataset_config == {**_stored_config(), "dismiss_banner": True}


def test_put_ignores_other_dataset_config_keys(auth_client, workspace):
    dataset = _make_dataset(workspace, dataset_config=_stored_config())

    response = auth_client.put(
        _url(dataset.id),
        {"dataset_config": {"label_moves": [], "environment": None}},
        format="json",
    )

    assert response.status_code == status.HTTP_200_OK, response.data
    dataset.refresh_from_db()
    assert dataset.dataset_config == _stored_config()


def test_put_registers_a_label_when_nothing_is_stored(auth_client, workspace):
    dataset = _make_dataset(workspace, dataset_config=None)

    response = auth_client.put(
        _url(dataset.id),
        {"dataset_config": {"environment_labels": ["preview"]}},
        format="json",
    )

    assert response.status_code == status.HTTP_200_OK, response.data
    dataset.refresh_from_db()
    assert dataset.dataset_config == {"environment_labels": ["preview"]}


@pytest.mark.parametrize(
    "labels",
    ["preview", [1], [""], ["Has Space"], ["x" * 31], None],
    ids=["not-a-list", "number", "empty", "space", "too-long", "null"],
)
def test_put_rejects_invalid_environment_labels(auth_client, workspace, labels):
    dataset = _make_dataset(workspace, dataset_config=_stored_config())

    response = auth_client.put(
        _url(dataset.id),
        {"dataset_config": {"environment_labels": labels}},
        format="json",
    )

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    dataset.refresh_from_db()
    assert dataset.dataset_config == _stored_config()


@pytest.mark.parametrize(
    "payload",
    [
        {"description": "x" * 501},
        {"tags": [f"t{i}" for i in range(21)]},
        {"tags": ["Has Space"]},
        {"tags": ["-leading-dash"]},
        {"tags": ["x" * 31]},
    ],
    ids=[
        "description-too-long",
        "too-many-tags",
        "tag-with-space",
        "tag-leading-dash",
        "tag-too-long",
    ],
)
def test_put_rejects_invalid_description_or_tags(auth_client, workspace, payload):
    dataset = _make_dataset(workspace, description="Old", tags=["old"])

    response = auth_client.put(_url(dataset.id), payload, format="json")

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    dataset.refresh_from_db()
    assert dataset.description == "Old"
    assert dataset.tags == ["old"]
