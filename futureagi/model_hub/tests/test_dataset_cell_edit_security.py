"""Security and tool-path tests for dataset cell and row edits."""

import pytest
from django.contrib.auth import get_user_model
from rest_framework import status
from rest_framework.test import APIClient, APIRequestFactory, force_authenticate

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.workspace import Workspace, WorkspaceMembership
from mcp_server.api_executor import (
    APIExecutionError,
    DjangoAPIExecutor,
    MCPRequestContext,
)
from mcp_server.generated_registry import GeneratedToolRegistry
from model_hub.models.choices import (
    DatasetSourceChoices,
    DataTypeChoices,
    ModelTypes,
    SourceChoices,
)
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from model_hub.views.develop_dataset import UpdateRowView
from tfc.constants.roles import OrganizationRoles

User = get_user_model()


def _create_dataset_with_cell(suffix: str, *, row_deleted: bool = False):
    org = Organization.objects.create(name=f"CellEditOrg-{suffix}")
    ws = Workspace.objects.create(
        name=f"CellEditWS-{suffix}",
        organization=org,
        is_default=True,
    )
    user = User.objects.create_user(
        email=f"celledit-{suffix}@example.com",
        password="testpassword123",
        organization=org,
    )
    OrganizationMembership.objects.create(
        user=user, organization=org, role=OrganizationRoles.ADMIN
    )
    WorkspaceMembership.objects.create(
        user=user, workspace=ws, role=OrganizationRoles.WORKSPACE_ADMIN
    )
    dataset = Dataset.objects.create(
        name=f"CellEditDataset-{suffix}",
        organization=org,
        workspace=ws,
        user=user,
        source=DatasetSourceChoices.BUILD.value,
        model_type=ModelTypes.GENERATIVE_LLM.value,
    )
    col = Column.objects.create(
        name="prompt",
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.OTHERS.value,
        dataset=dataset,
    )
    row = Row.objects.create(dataset=dataset, order=1, deleted=row_deleted)
    cell = Cell.objects.create(
        dataset=dataset,
        row=row,
        column=col,
        value="original",
    )
    return org, ws, user, dataset, col, row, cell


@pytest.mark.django_db
class TestDatasetCellEditSecurity:
    def test_update_cell_value_rejects_removed_row(self):
        _, ws, user, dataset, col, row, cell = _create_dataset_with_cell(
            "removed-row", row_deleted=True
        )
        client = APIClient()
        client.force_authenticate(user=user)

        resp = client.post(
            f"/model-hub/develops/{dataset.id}/update_cell_value/",
            {
                "row_id": str(row.id),
                "column_id": str(col.id),
                "new_value": "tampered",
            },
            format="json",
            HTTP_X_WORKSPACE_ID=str(ws.id),
        )

        assert resp.status_code == status.HTTP_404_NOT_FOUND
        cell.refresh_from_db()
        assert cell.value == "original"

    def test_update_dataset_cell_tool_via_api_executor_and_viewer_403(self):
        org, ws, admin_user, dataset, col, row, cell = _create_dataset_with_cell(
            "mcp-tool", row_deleted=False
        )
        tool = GeneratedToolRegistry.from_manifest().get("update_dataset_cell")
        assert tool is not None
        executor = DjangoAPIExecutor()

        # Authorized admin succeeds through API executor
        admin_ctx = MCPRequestContext(
            user=admin_user,
            organization=org,
            workspace=ws,
        )
        result = executor.execute_sync(
            tool,
            {
                "dataset_id": str(dataset.id),
                "row_id": str(row.id),
                "column_id": str(col.id),
                "new_value": "updated-by-tool",
            },
            admin_ctx,
        )
        assert result
        cell.refresh_from_db()
        assert cell.value == "updated-by-tool"

        # Viewer gets 403 and cell stays unchanged
        viewer = User.objects.create_user(
            email="celledit-viewer@example.com",
            password="testpassword123",
            organization=org,
        )
        OrganizationMembership.objects.create(
            user=viewer, organization=org, role=OrganizationRoles.MEMBER
        )
        WorkspaceMembership.objects.create(
            user=viewer, workspace=ws, role=OrganizationRoles.WORKSPACE_VIEWER
        )
        viewer_ctx = MCPRequestContext(
            user=viewer,
            organization=org,
            workspace=ws,
        )
        with pytest.raises(APIExecutionError) as exc_info:
            executor.execute_sync(
                tool,
                {
                    "dataset_id": str(dataset.id),
                    "row_id": str(row.id),
                    "column_id": str(col.id),
                    "new_value": "viewer-should-fail",
                },
                viewer_ctx,
            )
        assert exc_info.value.status_code == status.HTTP_403_FORBIDDEN
        cell.refresh_from_db()
        assert cell.value == "updated-by-tool"

    def test_update_row_view_is_scoped_to_caller_organization(self):
        _, _, _, dataset_a, col_a, row_a, cell_a = _create_dataset_with_cell(
            "rowview-a"
        )
        org_b, ws_b, user_b, _, _, _, _ = _create_dataset_with_cell("rowview-b")

        factory = APIRequestFactory()
        request = factory.put(
            f"/model-hub/develops/{dataset_a.id}/update_row/",
            {
                "rows": [
                    {
                        "id": str(row_a.id),
                        "cells": [{"column_name": col_a.name, "value": "cross-org"}],
                    }
                ]
            },
            format="json",
        )
        force_authenticate(request, user=user_b)
        request.organization = org_b
        request.workspace = ws_b

        response = UpdateRowView.as_view()(request, dataset_id=dataset_a.id)
        assert response.status_code == status.HTTP_404_NOT_FOUND
        cell_a.refresh_from_db()
        assert cell_a.value == "original"
