"""Version reads and mutations preserve inaccessible snapshot state."""

# Imported fixtures are resolved by pytest by name.
# ruff: noqa: F811

import pytest
from django.urls import reverse

from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from model_hub.models.dataset_versions import DatasetVersion, DatasetVersionItem
from model_hub.models.develop_dataset import Cell, Dataset
from model_hub.tests.test_dataset_version_api import version_api_dataset  # noqa: F401
from model_hub.tests.test_dataset_version_save import saved_row  # noqa: F401

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.usefixtures("urlconf_loaded_without_workspace_context"),
]


@pytest.mark.parametrize("boundary", ["organization", "workspace"])
@pytest.mark.parametrize(
    "operation", ["history", "detail", "table", "changes", "save", "restore", "rename"]
)
def test_inaccessible_versions_preserve_saved_values(
    auth_client, saved_row, organization, user, boundary, operation
):
    dataset, column, _, row, version = saved_row
    target_organization = (
        Organization.objects.create(name="Separate snapshot organization")
        if boundary == "organization"
        else organization
    )
    target_workspace = Workspace.no_workspace_objects.create(
        organization=target_organization,
        name="Separate snapshot workspace",
        created_by=user,
        is_default=False,
    )
    Dataset.no_workspace_objects.filter(pk=dataset.pk).update(
        organization=target_organization, workspace=target_workspace
    )
    versions = DatasetVersion.no_workspace_objects.filter(dataset_id=dataset.pk)
    items = DatasetVersionItem.no_workspace_objects.filter(
        dataset_version__dataset_id=dataset.pk
    )
    before_versions = list(versions.order_by("id").values())
    before_items = list(items.order_by("id").values())
    stored_version = versions.get(pk=version["id"])
    before_tags = list(stored_version.tags.order_by("id").values())

    list_url = reverse("dataset-version-list", kwargs={"dataset_id": dataset.pk})
    detail_url = reverse(
        "dataset-version-detail",
        kwargs={"dataset_id": dataset.pk, "version_id": version["id"]},
    )
    if operation == "save":
        response = auth_client.post(
            list_url,
            {
                "base_version_id": version["id"],
                "operations": [
                    {
                        "op": "update_cell",
                        "row_id": str(row.pk),
                        "column_id": str(column.pk),
                        "value": "Unauthorized replacement",
                    }
                ],
            },
            format="json",
        )
    elif operation == "restore":
        response = auth_client.post(
            list_url,
            {"base_version_id": version["id"], "restore_from": version["id"]},
            format="json",
        )
    elif operation == "rename":
        response = auth_client.patch(
            detail_url,
            {"description": "Unauthorized replacement", "tag": "other"},
            format="json",
        )
    else:
        suffix = f"{operation}/" if operation in {"table", "changes"} else ""
        response = auth_client.get(
            list_url if operation == "history" else detail_url + suffix
        )

    assert response.status_code == 404
    assert str(version["id"]) not in str(response.data)
    assert "Before" not in str(response.data)
    assert list(versions.order_by("id").values()) == before_versions
    assert list(items.order_by("id").values()) == before_items
    assert list(stored_version.tags.order_by("id").values()) == before_tags
    assert Cell.no_workspace_objects.get(row=row, column=column).value == "Before"
