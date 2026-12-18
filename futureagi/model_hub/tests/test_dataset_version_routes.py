"""Version detail PATCH, the changes read and their tenant refusals."""

import pytest
from django.urls import reverse
from rest_framework import status

from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from model_hub.models.dataset_versions import (
    DatasetVersion,
    DatasetVersionItem,
    DatasetVersionTag,
)
from model_hub.models.develop_dataset import Dataset

pytestmark = pytest.mark.django_db


@pytest.fixture
def routed_dataset(organization, workspace, user):
    return Dataset.objects.create(
        name="Version routes dataset",
        organization=organization,
        workspace=workspace,
        user=user,
        column_order=[],
        column_config={},
    )


def _detail(dataset, version):
    return reverse(
        "dataset-version-detail",
        kwargs={"dataset_id": dataset.id, "version_id": version.id},
    )


def _changes(dataset, version):
    return reverse(
        "dataset-version-changes",
        kwargs={"dataset_id": dataset.id, "version_id": version.id},
    )


def _foreign_dataset(user):
    other_org = Organization.objects.create(name="Other org for version routes")
    other_ws = Workspace.no_workspace_objects.create(
        name="Other workspace for version routes",
        organization=other_org,
        created_by=user,
        is_default=False,
    )
    return Dataset.no_workspace_objects.create(
        name="Foreign version dataset",
        organization=other_org,
        workspace=other_ws,
        user=user,
        column_order=[],
        column_config={},
    )


def test_patch_sets_description_and_tag_then_moves_the_tag(auth_client, routed_dataset):
    first = DatasetVersion.objects.create(dataset=routed_dataset)
    second = DatasetVersion.objects.create(dataset=routed_dataset)

    response = auth_client.patch(
        _detail(routed_dataset, first),
        {"description": "Baseline", "tag": "Golden-1"},
        format="json",
    )
    assert response.status_code == status.HTTP_200_OK, response.data
    result = response.json()["result"]
    assert result["version"]["id"] == str(first.id)
    assert result["version"]["description"] == "Baseline"
    assert result["tag_moved_from"] is None
    first.refresh_from_db()
    assert first.description == "Baseline"
    assert DatasetVersionTag.objects.get(dataset=routed_dataset).version_id == (
        first.id
    )

    moved = auth_client.patch(
        _detail(routed_dataset, second), {"tag": "golden-1"}, format="json"
    )
    assert moved.status_code == status.HTTP_200_OK, moved.data
    assert moved.json()["result"]["tag_moved_from"] == str(first.id)
    assert DatasetVersionTag.objects.get(dataset=routed_dataset).version_id == (
        second.id
    )


def test_patch_rejects_invalid_tag_and_unknown_fields(auth_client, routed_dataset):
    version = DatasetVersion.objects.create(dataset=routed_dataset)

    bad_tag = auth_client.patch(
        _detail(routed_dataset, version), {"tag": "no spaces!"}, format="json"
    )
    unknown = auth_client.patch(
        _detail(routed_dataset, version), {"items": []}, format="json"
    )
    environment = auth_client.patch(
        _detail(routed_dataset, version), {"tag": "production"}, format="json"
    )

    assert bad_tag.status_code == status.HTTP_400_BAD_REQUEST
    assert unknown.status_code == status.HTTP_400_BAD_REQUEST
    # Moving an environment label needs a note.
    assert environment.status_code == status.HTTP_400_BAD_REQUEST
    assert not DatasetVersionTag.objects.filter(dataset=routed_dataset).exists()


def test_patch_refuses_another_organizations_version(auth_client, user):
    foreign = _foreign_dataset(user)
    version = DatasetVersion.no_workspace_objects.create(
        dataset=foreign, description="Theirs"
    )

    response = auth_client.patch(
        _detail(foreign, version), {"description": "Mine now"}, format="json"
    )

    assert response.status_code == status.HTTP_404_NOT_FOUND
    version.refresh_from_db()
    assert version.description == "Theirs"


def test_changes_compares_a_version_with_its_parent(auth_client, routed_dataset):
    first = DatasetVersion.objects.create(dataset=routed_dataset)
    DatasetVersionItem.objects.create(dataset_version=first, input={"q": "one"})
    second = DatasetVersion.objects.create(dataset=routed_dataset)

    response = auth_client.get(_changes(routed_dataset, second))

    assert response.status_code == status.HTTP_200_OK, response.data
    assert response.json()["status"] is True
    missing = auth_client.get(
        _changes(routed_dataset, second),
        {"against": "00000000-0000-0000-0000-000000000000"},
    )
    assert missing.status_code == status.HTTP_404_NOT_FOUND


def test_changes_and_table_refuse_another_organizations_version(auth_client, user):
    foreign = _foreign_dataset(user)
    version = DatasetVersion.no_workspace_objects.create(dataset=foreign)
    table = reverse(
        "dataset-version-table",
        kwargs={"dataset_id": foreign.id, "version_id": version.id},
    )

    for url in (_changes(foreign, version), table):
        response = auth_client.get(url)
        assert response.status_code == status.HTTP_404_NOT_FOUND, url
        assert str(version.id) not in str(response.data)
