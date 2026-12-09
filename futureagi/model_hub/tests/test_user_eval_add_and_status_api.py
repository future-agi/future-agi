"""API tests for AddUserEvalView result payload (G1) and UserEvalStatusView (G2).

Covers Linear OME-1363:
- POST /model-hub/develops/{dataset_id}/add_user_eval/ returns {"id", "column_id"}
  inside the standard GeneralMethods success envelope (column_id is null when run=false).
- GET /model-hub/develops/{dataset_id}/user-evals/{user_eval_id}/status/ returns the
  eval's status, result cell counts, and updated_at with strict tenant/dataset scoping.
"""

import uuid
from datetime import datetime
from unittest.mock import patch

import pytest
from django.db.models import Max
from rest_framework import status
from rest_framework.test import APIClient

from accounts.models import Organization, User
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.workspace import Workspace, WorkspaceMembership
from conftest import WorkspaceAwareAPIClient
from model_hub.models.choices import (
    CellStatus,
    DatasetSourceChoices,
    DataTypeChoices,
    SourceChoices,
    StatusType,
)
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from model_hub.models.evals_metric import EvalTemplate, UserEvalMetric
from model_hub.tests.network_isolation import no_external_lookups  # noqa: F401
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.middleware.workspace_context import (
    clear_workspace_context,
    set_workspace_context,
)

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.usefixtures("urlconf_loaded_without_workspace_context"),
]


def _create_tenant(label):
    """Build an isolated organization, owner user, default workspace, and dataset."""
    clear_workspace_context()
    org = Organization.objects.create(name=f"Eval Status Org {label}")
    set_workspace_context(organization=org)
    user = User.objects.create_user(
        email=f"eval-status-{label}-{uuid.uuid4().hex[:8]}@example.com",
        password="testpassword123",
        name=f"Eval Status User {label}",
        organization=org,
        organization_role=OrganizationRoles.OWNER,
    )
    org_membership, _ = OrganizationMembership.no_workspace_objects.get_or_create(
        user=user,
        organization=org,
        defaults={
            "role": OrganizationRoles.OWNER,
            "level": Level.OWNER,
            "is_active": True,
        },
    )
    workspace = Workspace.objects.create(
        name=f"Default Workspace {label}",
        organization=org,
        is_default=True,
        is_active=True,
        created_by=user,
    )
    WorkspaceMembership.no_workspace_objects.get_or_create(
        user=user,
        workspace=workspace,
        defaults={
            "role": "workspace_admin",
            "level": Level.OWNER,
            "is_active": True,
            "organization_membership": org_membership,
        },
    )
    set_workspace_context(workspace=workspace, organization=org, user=user)
    dataset = Dataset.objects.create(
        name=f"Eval Status Dataset {label}",
        organization=org,
        workspace=workspace,
        source=DatasetSourceChoices.BUILD.value,
    )
    dataset.column_order = []
    dataset.save()
    output_column = Column.objects.create(
        name="Output Column",
        dataset=dataset,
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.OTHERS.value,
    )
    dataset.column_order.append(str(output_column.id))
    dataset.save()
    template = EvalTemplate.objects.create(
        name=f"eval-status-template-{label}-{uuid.uuid4().hex[:6]}",
        organization=org,
        workspace=workspace,
        criteria="Evaluate the following: {{output}}",
        model="gpt-4",
    )
    clear_workspace_context()
    return {
        "org": org,
        "user": user,
        "workspace": workspace,
        "dataset": dataset,
        "output_column": output_column,
        "template": template,
    }


def _client_for(tenant, workspace=None):
    client = WorkspaceAwareAPIClient()
    client.force_authenticate(user=tenant["user"])
    client.set_workspace(workspace or tenant["workspace"])
    return client


@pytest.fixture
def tenant_a(db):
    tenant = _create_tenant("A")
    client = _client_for(tenant)
    tenant["client"] = client
    yield tenant
    client.stop_workspace_injection()
    clear_workspace_context()


@pytest.fixture
def tenant_b(db):
    tenant = _create_tenant("B")
    client = _client_for(tenant)
    tenant["client"] = client
    yield tenant
    client.stop_workspace_injection()
    clear_workspace_context()


@pytest.fixture
def valid_eval_config():
    return {
        "model": "gpt-4",
        "mapping": {
            "output": "Output Column",
        },
        "config": {},
    }


def _status_url(dataset_id, user_eval_id):
    return f"/model-hub/develops/{dataset_id}/user-evals/{user_eval_id}/status/"


def _add_eval_url(dataset_id):
    return f"/model-hub/develops/{dataset_id}/add_user_eval/"


class TestAddUserEvalResponse:
    """Tests for G1: AddUserEvalView returns created id and result column_id."""

    def test_add_user_eval_run_false_returns_id_and_null_column_id(
        self, tenant_a, valid_eval_config
    ):
        dataset = tenant_a["dataset"]
        template = tenant_a["template"]
        payload = {
            "name": "saved-only-eval",
            "template_id": str(template.id),
            "config": valid_eval_config,
            "run": False,
        }

        response = tenant_a["client"].post(
            _add_eval_url(dataset.id),
            payload,
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK, response.content
        body = response.json()
        assert body["status"] is True
        result = body["result"]
        assert isinstance(result, dict)
        assert set(result.keys()) == {"id", "column_id"}
        assert result["column_id"] is None

        metric = UserEvalMetric.no_workspace_objects.get(id=result["id"])
        assert str(metric.id) == result["id"]
        assert metric.dataset_id == dataset.id
        assert metric.name == "saved-only-eval"
        assert metric.status == StatusType.INACTIVE.value
        assert not Column.no_workspace_objects.filter(
            dataset=dataset,
            source=SourceChoices.EVALUATION.value,
            source_id=str(metric.id),
            deleted=False,
        ).exists()

    def test_add_user_eval_run_true_returns_id_and_result_column_id(
        self, tenant_a, valid_eval_config
    ):
        dataset = tenant_a["dataset"]
        template = tenant_a["template"]
        payload = {
            "name": "run-now-eval",
            "template_id": str(template.id),
            "config": valid_eval_config,
            "run": True,
        }

        with patch("model_hub.views.develop_dataset.run_evaluation_task.apply_async"):
            response = tenant_a["client"].post(
                _add_eval_url(dataset.id),
                payload,
                format="json",
            )

        assert response.status_code == status.HTTP_200_OK, response.content
        body = response.json()
        assert body["status"] is True
        result = body["result"]
        assert isinstance(result, dict)
        assert set(result.keys()) == {"id", "column_id"}
        assert result["column_id"] is not None

        metric = UserEvalMetric.no_workspace_objects.get(id=result["id"])
        assert str(metric.id) == result["id"]
        assert metric.dataset_id == dataset.id
        assert metric.name == "run-now-eval"
        assert metric.status == StatusType.NOT_STARTED.value

        column = Column.no_workspace_objects.get(id=result["column_id"])
        assert column.dataset_id == dataset.id
        assert column.source == SourceChoices.EVALUATION.value
        assert column.source_id == str(metric.id)

    def test_add_user_eval_response_serializer_accepts_uuid_and_null_column_id(self):
        from model_hub.serializers.develop_dataset_contracts import (
            AddUserEvalResponseSerializer,
        )

        with_column = AddUserEvalResponseSerializer(
            data={
                "status": True,
                "result": {
                    "id": str(uuid.uuid4()),
                    "column_id": str(uuid.uuid4()),
                },
            }
        )
        assert with_column.is_valid(), with_column.errors

        without_column = AddUserEvalResponseSerializer(
            data={
                "status": True,
                "result": {
                    "id": str(uuid.uuid4()),
                    "column_id": None,
                },
            }
        )
        assert without_column.is_valid(), without_column.errors


class TestUserEvalStatusView:
    """Tests for G2: GET /model-hub/develops/{dataset_id}/user-evals/{user_eval_id}/status/."""

    def test_status_counts_mixed_cell_states_and_excludes_reason_and_deleted_cells(
        self, tenant_a
    ):
        dataset = tenant_a["dataset"]
        clear_workspace_context()
        metric = UserEvalMetric.no_workspace_objects.create(
            name="Mixed State Eval",
            dataset=dataset,
            organization=tenant_a["org"],
            workspace=tenant_a["workspace"],
            template=tenant_a["template"],
            status=StatusType.RUNNING.value,
            config={"mapping": {}},
        )
        other_metric = UserEvalMetric.no_workspace_objects.create(
            name="Other Dataset Eval",
            dataset=dataset,
            organization=tenant_a["org"],
            workspace=tenant_a["workspace"],
            template=tenant_a["template"],
            status=StatusType.COMPLETED.value,
            config={"mapping": {}},
        )
        eval_column = Column.no_workspace_objects.create(
            name=metric.name,
            dataset=dataset,
            data_type=DataTypeChoices.BOOLEAN.value,
            source=SourceChoices.EVALUATION.value,
            source_id=str(metric.id),
        )
        reason_column = Column.no_workspace_objects.create(
            name=f"{metric.name}-reason",
            dataset=dataset,
            data_type=DataTypeChoices.TEXT.value,
            source=SourceChoices.EVALUATION_REASON.value,
            source_id=f"{eval_column.id}-sourceid-{metric.id}",
        )
        other_eval_column = Column.no_workspace_objects.create(
            name=other_metric.name,
            dataset=dataset,
            data_type=DataTypeChoices.BOOLEAN.value,
            source=SourceChoices.EVALUATION.value,
            source_id=str(other_metric.id),
        )

        active_statuses = [
            CellStatus.PASS.value,
            CellStatus.PASS.value,
            CellStatus.PASS.value,
            CellStatus.ERROR.value,
            CellStatus.RUNNING.value,
            CellStatus.RUNNING.value,
        ]
        for idx, cell_status in enumerate(active_statuses):
            row = Row.no_workspace_objects.create(dataset=dataset, order=idx)
            Cell.no_workspace_objects.create(
                dataset=dataset,
                column=eval_column,
                row=row,
                value="true" if cell_status == CellStatus.PASS.value else "",
                status=cell_status,
            )
            # Paired reason cell and another eval's cell must not inflate counts.
            Cell.no_workspace_objects.create(
                dataset=dataset,
                column=reason_column,
                row=row,
                value="reason text",
                status=cell_status,
            )
            Cell.no_workspace_objects.create(
                dataset=dataset,
                column=other_eval_column,
                row=row,
                value="true",
                status=CellStatus.PASS.value,
            )

        # Soft-deleted cell on an active row must be excluded.
        deleted_cell_row = Row.no_workspace_objects.create(dataset=dataset, order=100)
        Cell.no_workspace_objects.create(
            dataset=dataset,
            column=eval_column,
            row=deleted_cell_row,
            value="true",
            status=CellStatus.PASS.value,
            deleted=True,
        )

        # Cell on a soft-deleted row must be excluded.
        deleted_row = Row.no_workspace_objects.create(
            dataset=dataset, order=101, deleted=True
        )
        Cell.no_workspace_objects.create(
            dataset=dataset,
            column=eval_column,
            row=deleted_row,
            value="true",
            status=CellStatus.ERROR.value,
        )

        metric.refresh_from_db()
        response = tenant_a["client"].get(_status_url(dataset.id, metric.id))

        assert response.status_code == status.HTTP_200_OK, response.content
        body = response.json()
        assert body["status"] is True
        result = body["result"]
        assert result["status"] == StatusType.RUNNING.value
        assert result["cells"] == {
            "total": 6,
            "pass": 3,
            "error": 1,
            "running": 2,
        }
        # updated_at is the newest of the eval's own change and its counted
        # result cells' changes (the runner's status writes skip auto_now).
        last_cell_update = Cell.no_workspace_objects.filter(
            column=eval_column, deleted=False, row__deleted=False
        ).aggregate(m=Max("updated_at"))["m"]
        expected = max(metric.updated_at, last_cell_update)
        assert last_cell_update > metric.updated_at
        assert result["updated_at"] == expected.isoformat()
        parsed_timestamp = datetime.fromisoformat(result["updated_at"])
        assert parsed_timestamp == expected

        from model_hub.serializers.develop_dataset_contracts import (
            UserEvalStatusResponseSerializer,
        )

        serializer = UserEvalStatusResponseSerializer(data=body)
        assert serializer.is_valid(), serializer.errors

    def test_status_returns_zero_counts_before_result_cells_exist(self, tenant_a):
        dataset = tenant_a["dataset"]
        clear_workspace_context()
        metric = UserEvalMetric.no_workspace_objects.create(
            name="Not Yet Run Eval",
            dataset=dataset,
            organization=tenant_a["org"],
            workspace=tenant_a["workspace"],
            template=tenant_a["template"],
            status=StatusType.INACTIVE.value,
            config={"mapping": {}},
        )
        metric.refresh_from_db()

        response = tenant_a["client"].get(_status_url(dataset.id, metric.id))

        assert response.status_code == status.HTTP_200_OK, response.content
        body = response.json()
        assert body["status"] is True
        assert body["result"] == {
            "status": StatusType.INACTIVE.value,
            "cells": {"total": 0, "pass": 0, "error": 0, "running": 0},
            "updated_at": metric.updated_at.isoformat(),
        }

    @pytest.mark.parametrize(
        "eval_status",
        [
            StatusType.NOT_STARTED.value,
            StatusType.RUNNING.value,
            StatusType.COMPLETED.value,
            StatusType.ERROR.value,
            StatusType.INACTIVE.value,
        ],
    )
    def test_status_preserves_existing_user_eval_status_names(
        self, tenant_a, eval_status
    ):
        dataset = tenant_a["dataset"]
        clear_workspace_context()
        metric = UserEvalMetric.no_workspace_objects.create(
            name=f"Eval {eval_status}",
            dataset=dataset,
            organization=tenant_a["org"],
            workspace=tenant_a["workspace"],
            template=tenant_a["template"],
            status=eval_status,
            config={"mapping": {}},
        )

        response = tenant_a["client"].get(_status_url(dataset.id, metric.id))

        assert response.status_code == status.HTTP_200_OK, response.content
        assert response.json()["result"]["status"] == eval_status

    def test_status_returns_404_for_other_organizations_eval(self, tenant_a, tenant_b):
        clear_workspace_context()
        other_dataset = tenant_b["dataset"]
        other_metric = UserEvalMetric.no_workspace_objects.create(
            name="Tenant B Secret Eval",
            dataset=other_dataset,
            organization=tenant_b["org"],
            workspace=tenant_b["workspace"],
            template=tenant_b["template"],
            status=StatusType.COMPLETED.value,
            config={"mapping": {}},
        )
        other_col = Column.no_workspace_objects.create(
            name=other_metric.name,
            dataset=other_dataset,
            data_type=DataTypeChoices.BOOLEAN.value,
            source=SourceChoices.EVALUATION.value,
            source_id=str(other_metric.id),
        )
        other_row = Row.no_workspace_objects.create(dataset=other_dataset, order=0)
        Cell.no_workspace_objects.create(
            dataset=other_dataset,
            column=other_col,
            row=other_row,
            value="true",
            status=CellStatus.PASS.value,
        )

        # Positive control: tenant B can read its own eval status.
        owner_response = tenant_b["client"].get(
            _status_url(other_dataset.id, other_metric.id)
        )
        assert owner_response.status_code == status.HTTP_200_OK, owner_response.content
        assert owner_response.json()["result"]["cells"]["total"] == 1

        # Tenant A addressing tenant B's dataset + eval gets 404 with no eval data.
        cross_org_direct = tenant_a["client"].get(
            _status_url(other_dataset.id, other_metric.id)
        )
        assert cross_org_direct.status_code == status.HTTP_404_NOT_FOUND
        assert "cells" not in str(cross_org_direct.content)

        # Tenant A pairing its own dataset with tenant B's eval also gets 404.
        cross_org_mixed = tenant_a["client"].get(
            _status_url(tenant_a["dataset"].id, other_metric.id)
        )
        assert cross_org_mixed.status_code == status.HTTP_404_NOT_FOUND
        assert "cells" not in str(cross_org_mixed.content)

    def test_status_returns_404_for_eval_from_different_dataset(self, tenant_a):
        clear_workspace_context()
        second_dataset = Dataset.no_workspace_objects.create(
            name="Second Dataset Same Org",
            organization=tenant_a["org"],
            workspace=tenant_a["workspace"],
            source=DatasetSourceChoices.BUILD.value,
        )
        second_metric = UserEvalMetric.no_workspace_objects.create(
            name="Second Dataset Eval",
            dataset=second_dataset,
            organization=tenant_a["org"],
            workspace=tenant_a["workspace"],
            template=tenant_a["template"],
            status=StatusType.COMPLETED.value,
            config={"mapping": {}},
        )
        second_col = Column.no_workspace_objects.create(
            name=second_metric.name,
            dataset=second_dataset,
            data_type=DataTypeChoices.BOOLEAN.value,
            source=SourceChoices.EVALUATION.value,
            source_id=str(second_metric.id),
        )
        second_row = Row.no_workspace_objects.create(dataset=second_dataset, order=0)
        Cell.no_workspace_objects.create(
            dataset=second_dataset,
            column=second_col,
            row=second_row,
            value="true",
            status=CellStatus.PASS.value,
        )

        # Positive control: reading through the eval's own dataset succeeds.
        own_response = tenant_a["client"].get(
            _status_url(second_dataset.id, second_metric.id)
        )
        assert own_response.status_code == status.HTTP_200_OK, own_response.content
        assert own_response.json()["result"]["cells"]["total"] == 1

        # Reading through a different dataset in the same org must be 404.
        wrong_dataset_response = tenant_a["client"].get(
            _status_url(tenant_a["dataset"].id, second_metric.id)
        )
        assert wrong_dataset_response.status_code == status.HTTP_404_NOT_FOUND
        assert "cells" not in str(wrong_dataset_response.content)

    def test_status_returns_404_for_other_workspaces_eval(self, tenant_a):
        clear_workspace_context()
        other_workspace = Workspace.no_workspace_objects.create(
            name="Other Workspace Same Org",
            organization=tenant_a["org"],
            is_default=False,
            is_active=True,
            created_by=tenant_a["user"],
        )
        other_dataset = Dataset.no_workspace_objects.create(
            name="Other Workspace Dataset",
            organization=tenant_a["org"],
            workspace=other_workspace,
            source=DatasetSourceChoices.BUILD.value,
        )
        other_metric = UserEvalMetric.no_workspace_objects.create(
            name="Other Workspace Eval",
            dataset=other_dataset,
            organization=tenant_a["org"],
            workspace=other_workspace,
            template=tenant_a["template"],
            status=StatusType.RUNNING.value,
            config={"mapping": {}},
        )
        other_dataset.refresh_from_db()
        other_metric.refresh_from_db()
        assert other_dataset.workspace_id == other_workspace.id
        assert other_metric.workspace_id == other_workspace.id

        direct_response = tenant_a["client"].get(
            _status_url(other_dataset.id, other_metric.id)
        )
        assert direct_response.status_code == status.HTTP_404_NOT_FOUND

        mixed_response = tenant_a["client"].get(
            _status_url(tenant_a["dataset"].id, other_metric.id)
        )
        assert mixed_response.status_code == status.HTTP_404_NOT_FOUND

    def test_status_requires_authentication(self, tenant_a):
        dataset = tenant_a["dataset"]
        clear_workspace_context()
        metric = UserEvalMetric.no_workspace_objects.create(
            name="Auth Required Eval",
            dataset=dataset,
            organization=tenant_a["org"],
            workspace=tenant_a["workspace"],
            template=tenant_a["template"],
            status=StatusType.RUNNING.value,
            config={"mapping": {}},
        )

        anon_client = APIClient()
        response = anon_client.get(_status_url(dataset.id, metric.id))

        assert response.status_code in (
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
        )

    def test_status_returns_404_for_unknown_or_deleted_eval(self, tenant_a):
        dataset = tenant_a["dataset"]
        clear_workspace_context()
        deleted_metric = UserEvalMetric.no_workspace_objects.create(
            name="Deleted Eval",
            dataset=dataset,
            organization=tenant_a["org"],
            workspace=tenant_a["workspace"],
            template=tenant_a["template"],
            status=StatusType.COMPLETED.value,
            config={"mapping": {}},
            deleted=True,
        )

        unknown_response = tenant_a["client"].get(_status_url(dataset.id, uuid.uuid4()))
        assert unknown_response.status_code == status.HTTP_404_NOT_FOUND

        deleted_response = tenant_a["client"].get(
            _status_url(dataset.id, deleted_metric.id)
        )
        assert deleted_response.status_code == status.HTTP_404_NOT_FOUND

    def test_status_response_serializer_accepts_iso_and_null_updated_at(self):
        from model_hub.serializers.develop_dataset_contracts import (
            UserEvalStatusResponseSerializer,
        )

        with_time = UserEvalStatusResponseSerializer(
            data={
                "status": True,
                "result": {
                    "status": StatusType.COMPLETED.value,
                    "cells": {"total": 3, "pass": 2, "error": 1, "running": 0},
                    "updated_at": "2026-12-01T00:00:00+00:00",
                },
            }
        )
        assert with_time.is_valid(), with_time.errors

        without_time = UserEvalStatusResponseSerializer(
            data={
                "status": True,
                "result": {
                    "status": StatusType.INACTIVE.value,
                    "cells": {"total": 0, "pass": 0, "error": 0, "running": 0},
                    "updated_at": None,
                },
            }
        )
        assert without_time.is_valid(), without_time.errors
