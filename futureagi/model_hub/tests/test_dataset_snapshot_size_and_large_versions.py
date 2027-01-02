"""PG16 regression tests for dataset snapshot size warnings and >10k-row versions."""

import uuid
from unittest.mock import patch

import pytest
from django.test import override_settings
from django.urls import reverse
from rest_framework import status
from rest_framework.exceptions import ValidationError as RequestValidationError

from accounts.models import Organization, User
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.workspace import Workspace, WorkspaceMembership
from model_hub.models.choices import (
    DatasetSourceChoices,
    DataTypeChoices,
    SourceChoices,
)
from model_hub.models.dataset_versions import DatasetVersion, DatasetVersionItem
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from model_hub.services.dataset_version_save import (
    SaveError,
    live_rows,
    saved_rows,
    snapshot_size_warning,
)
from tfc.constants.levels import Level
from tfc.middleware.workspace_context import set_workspace_context


def _make_tenant(prefix: str):
    org = Organization.objects.create(name=f"{prefix} Org")
    user = User.objects.create_user(
        email=f"{prefix.lower()}-{uuid.uuid4().hex[:8]}@example.com",
        password="testpassword123",
        name=f"{prefix} Admin",
        organization=org,
    )
    workspace = Workspace.objects.create(
        name=f"{prefix} Workspace",
        organization=org,
        is_default=True,
        created_by=user,
    )
    OrganizationMembership.no_workspace_objects.get_or_create(
        user=user,
        organization=org,
        defaults={"level": Level.OWNER, "is_active": True},
    )
    WorkspaceMembership.no_workspace_objects.get_or_create(
        user=user,
        workspace=workspace,
        defaults={"level": Level.WORKSPACE_ADMIN, "is_active": True},
    )
    return org, workspace, user


def _auth_client(user, workspace):
    from conftest import WorkspaceAwareAPIClient

    client = WorkspaceAwareAPIClient()
    client.force_authenticate(user=user)
    client.set_workspace(workspace)
    set_workspace_context(workspace=workspace, organization=user.organization)
    return client


def test_snapshot_size_warning_reports_thresholds_and_copy():
    small = snapshot_size_warning(row_count=100, byte_size=1024)
    assert small["exceeds_rows"] is False
    assert small["exceeds_bytes"] is False
    assert small["warning"] is None

    too_many_rows = snapshot_size_warning(row_count=100_001)
    assert too_many_rows["exceeds_rows"] is True
    assert too_many_rows["warning"].startswith("Snapshots support")
    assert "100,000" in too_many_rows["warning"]

    too_large_bytes = snapshot_size_warning(row_count=50, byte_size=200 * 1024 * 1024)
    assert too_large_bytes["exceeds_bytes"] is True
    assert too_large_bytes["warning"].startswith("Snapshots support")
    assert "128 MiB" in too_large_bytes["warning"]

    with override_settings(
        DATASET_SNAPSHOT_MAX_ROWS=500,
        DATASET_SNAPSHOT_MAX_BYTES=2 * 1024 * 1024,
    ):
        custom = snapshot_size_warning(row_count=501)
        assert custom["max_rows"] == 500
        assert custom["exceeds_rows"] is True
        assert custom["warning"].startswith("Snapshots support")


@pytest.mark.django_db
def test_large_dataset_version_save_read_and_restore_above_10k_cap():
    """Datasets above the old 10,000-row cap save, read, reload, and restore cleanly."""
    org, workspace, user = _make_tenant("LargeVersion10k")
    client = _auth_client(user, workspace)

    dataset = Dataset.objects.create(
        name="Large 10500 Row Dataset",
        organization=org,
        workspace=workspace,
        user=user,
        source=DatasetSourceChoices.BUILD.value,
        column_order=[],
        column_config={},
    )
    col = Column.objects.create(
        name="prompt",
        dataset=dataset,
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.OTHERS.value,
    )
    dataset.column_order = [str(col.id)]
    dataset.save(update_fields=["column_order"])

    total = 10_500
    rows = [Row(dataset=dataset, order=i) for i in range(total)]
    Row.objects.bulk_create(rows, batch_size=2000)
    Cell.objects.bulk_create(
        [
            Cell(dataset=dataset, column=col, row=row, value=f"row-{idx}")
            for idx, row in enumerate(rows)
        ],
        batch_size=2000,
    )

    versions_url = reverse("dataset-version-list", kwargs={"dataset_id": dataset.id})

    # Edit one cell and save v1 through the HTTP API
    save_resp = client.post(
        versions_url,
        {
            "base_version_id": None,
            "description": "edit row 0 above 10k cap",
            "operations": [
                {
                    "op": "update_cell",
                    "row_id": str(rows[0].id),
                    "column_id": str(col.id),
                    "value": "row-0-v1",
                }
            ],
        },
        format="json",
    )
    assert save_resp.status_code == status.HTTP_201_CREATED, save_resp.content
    v1_id = save_resp.json()["result"]["version"]["id"]
    v1 = DatasetVersion.objects.get(id=v1_id)
    assert (
        DatasetVersionItem.objects.filter(dataset_version=v1, deleted=False).count()
        == total
    )
    loaded_v1 = saved_rows(v1)
    assert len(loaded_v1) == total
    assert loaded_v1[str(rows[0].id)]["values"][str(col.id)] == "row-0-v1"

    # Reload via version detail and version table endpoints
    table_url = reverse(
        "dataset-version-table",
        kwargs={"dataset_id": dataset.id, "version_id": v1.id},
    )
    table_resp = client.get(table_url, {"current_page_index": 0, "page_size": 10})
    assert table_resp.status_code == status.HTTP_200_OK, table_resp.content
    table_result = table_resp.json()["result"]
    assert table_result["metadata"]["total_rows"] == total
    assert table_result["table"][0][str(col.id)]["cell_value"] == "row-0-v1"

    # Mutate live cell and soft-delete 50 rows; v1 stays immutable
    first_cell = Cell.objects.get(dataset=dataset, row=rows[0], column=col)
    first_cell.value = "mutated-after-v1"
    first_cell.save(update_fields=["value"])
    Row.objects.filter(id__in=[r.id for r in rows[10:60]]).update(deleted=True)
    assert Row.objects.filter(dataset=dataset, deleted=False).count() == total - 50
    assert len(saved_rows(v1)) == total

    # Restore v1 through the HTTP API -> creates v2 with all 10,500 rows restored
    with patch(
        "model_hub.views.develop_dataset.log_and_deduct_cost_for_resource_request",
        None,
    ):
        restore_resp = client.post(
            versions_url,
            {
                "base_version_id": str(v1.id),
                "restore_from": str(v1.id),
                "description": "restore v1",
            },
            format="json",
        )
    assert restore_resp.status_code == status.HTTP_201_CREATED, restore_resp.content
    v2_id = restore_resp.json()["result"]["version"]["id"]
    v2 = DatasetVersion.objects.get(id=v2_id)
    assert (
        DatasetVersionItem.objects.filter(dataset_version=v2, deleted=False).count()
        == total
    )
    assert Row.objects.filter(dataset=dataset, deleted=False).count() == total
    first_cell.refresh_from_db()
    assert first_cell.value == "row-0-v1"
    assert len(saved_rows(v2)) == total


@pytest.mark.django_db
def test_live_rows_enforces_configured_row_and_byte_caps():
    org, workspace, user = _make_tenant("SnapshotCap")
    set_workspace_context(workspace=workspace, organization=org)
    dataset = Dataset.objects.create(
        name="Snapshot Cap Dataset",
        organization=org,
        workspace=workspace,
        user=user,
        source=DatasetSourceChoices.BUILD.value,
        column_order=[],
        column_config={},
    )
    col = Column.objects.create(
        name="payload",
        dataset=dataset,
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.OTHERS.value,
    )
    rows = Row.objects.bulk_create([Row(dataset=dataset, order=i) for i in range(12)])
    Cell.objects.bulk_create(
        [
            Cell(dataset=dataset, row=r, column=col, value="x" * (1024 * 1024))
            for r in rows
        ]
    )

    with override_settings(DATASET_SNAPSHOT_MAX_BYTES=20 * 1024 * 1024):
        snap = live_rows(dataset, [col.id])
        assert len(snap) == 12

    with override_settings(DATASET_SNAPSHOT_MAX_ROWS=10):
        with pytest.raises(SaveError, match="Snapshots support at most 10 rows"):
            live_rows(dataset, [col.id])


def _seed_selection_delete_dataset(prefix: str):
    org, workspace, user = _make_tenant(prefix)
    set_workspace_context(workspace=workspace, organization=org)
    client = _auth_client(user, workspace)
    dataset = Dataset.objects.create(
        name=f"{prefix} Dataset",
        organization=org,
        workspace=workspace,
        user=user,
        source=DatasetSourceChoices.BUILD.value,
        column_order=[],
        column_config={},
    )
    col = Column.objects.create(
        name="score",
        dataset=dataset,
        data_type=DataTypeChoices.FLOAT.value,
        source=SourceChoices.OTHERS.value,
    )
    rows = Row.objects.bulk_create([Row(dataset=dataset, order=i) for i in range(3)])
    Cell.objects.bulk_create(
        [
            Cell(dataset=dataset, row=rows[0], column=col, value="0.2"),
            Cell(dataset=dataset, row=rows[1], column=col, value="0.8"),
            Cell(dataset=dataset, row=rows[2], column=col, value="0.9"),
        ]
    )
    versions_url = reverse("dataset-version-list", kwargs={"dataset_id": dataset.id})
    init_resp = client.post(
        versions_url,
        {
            "base_version_id": None,
            "description": "initial version",
            "operations": [
                {
                    "op": "update_cell",
                    "row_id": str(rows[0].id),
                    "column_id": str(col.id),
                    "value": "0.25",
                }
            ],
        },
        format="json",
    )
    assert init_resp.status_code == status.HTTP_201_CREATED, init_resp.content
    v1_id = init_resp.json()["result"]["version"]["id"]
    return client, dataset, col, rows, versions_url, v1_id


@pytest.mark.django_db
def test_delete_rows_selection_rejects_nested_column_id_without_deleting_rows():
    from model_hub.views.develop_dataset import GetDatasetTableView

    client, dataset, col, rows, versions_url, v1_id = _seed_selection_delete_dataset(
        "NestedFilter"
    )
    nested_filter = {
        "column_id": f"{col.id}::score",
        "filter_config": {
            "filter_type": "number",
            "filter_op": "greater_than",
            "filter_value": "0.5",
        },
    }

    resp = client.post(
        versions_url,
        {
            "base_version_id": v1_id,
            "operations": [
                {
                    "op": "delete_rows",
                    "selection": {
                        "selected_all_rows": True,
                        "filters": [nested_filter],
                    },
                }
            ],
        },
        format="json",
    )
    assert resp.status_code == status.HTTP_400_BAD_REQUEST, resp.content
    assert Row.objects.filter(dataset=dataset, deleted=False).count() == len(rows)
    assert DatasetVersion.objects.filter(dataset=dataset).count() == 1

    # The table applies a path into a JSON or array column; this one is text.
    with pytest.raises(RequestValidationError, match="Nested dataset paths require"):
        GetDatasetTableView()._apply_filters(
            Cell.objects.filter(dataset=dataset, deleted=False),
            Row.objects.filter(dataset=dataset),
            [nested_filter],
            [],
            {str(col.id): col},
            strict=True,
        )


@pytest.mark.django_db
def test_delete_rows_selection_rejects_unknown_column_id_without_deleting_rows():
    from model_hub.views.develop_dataset import GetDatasetTableView

    client, dataset, col, rows, versions_url, v1_id = _seed_selection_delete_dataset(
        "UnknownColFilter"
    )
    unknown_col_id = str(uuid.uuid4())
    unknown_number_filter = {
        "column_id": unknown_col_id,
        "filter_config": {
            "filter_type": "number",
            "filter_op": "greater_than",
            "filter_value": "0.5",
        },
    }
    unknown_null_filter = {
        "column_id": unknown_col_id,
        "filter_config": {
            "filter_type": "text",
            "filter_op": "is_null",
        },
    }

    for bad_filter in (unknown_number_filter, unknown_null_filter):
        resp = client.post(
            versions_url,
            {
                "base_version_id": v1_id,
                "operations": [
                    {
                        "op": "delete_rows",
                        "selection": {
                            "selected_all_rows": True,
                            "filters": [bad_filter],
                        },
                    }
                ],
            },
            format="json",
        )
        assert resp.status_code == status.HTTP_400_BAD_REQUEST, resp.content

    assert Row.objects.filter(dataset=dataset, deleted=False).count() == len(rows)
    assert DatasetVersion.objects.filter(dataset=dataset).count() == 1

    with pytest.raises(ValueError, match="Unknown filter column"):
        GetDatasetTableView()._apply_filters(
            Cell.objects.filter(dataset=dataset, deleted=False),
            Row.objects.filter(dataset=dataset),
            [unknown_number_filter],
            [],
            {str(col.id): col},
            strict=True,
        )
