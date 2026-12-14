"""Tenant and workspace scoping tests for dataset evaluation statistics."""

from unittest.mock import patch

import pytest
from django.contrib.auth import get_user_model
from rest_framework import status
from rest_framework.test import APIClient, APIRequestFactory, force_authenticate

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.workspace import Workspace, WorkspaceMembership
from model_hub.models.choices import (
    CellStatus,
    DatasetSourceChoices,
    DataTypeChoices,
    ModelTypes,
    OwnerChoices,
    SourceChoices,
)
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from model_hub.models.evals_metric import EvalTemplate, UserEvalMetric
from model_hub.utils.SQL_queries import SQLQueryHandler
from model_hub.views.eval_runner import DatasetEvalStatsView
from tfc.constants.roles import OrganizationRoles

User = get_user_model()


def _create_org_user_dataset(suffix: str):
    org = Organization.objects.create(name=f"EvalStatsOrg-{suffix}")
    ws = Workspace.objects.create(
        name=f"EvalStatsWS-{suffix}",
        organization=org,
        is_default=True,
    )
    user = User.objects.create_user(
        email=f"evalstats-{suffix}@example.com",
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
        name=f"EvalStatsDataset-{suffix}",
        organization=org,
        workspace=ws,
        user=user,
        source=DatasetSourceChoices.BUILD.value,
        model_type=ModelTypes.GENERATIVE_LLM.value,
    )
    template = EvalTemplate.objects.create(
        name=f"eval-stats-template-{suffix}",
        organization=org,
        workspace=ws,
        owner=OwnerChoices.USER.value,
        config={},
    )
    metric = UserEvalMetric.objects.create(
        name=f"EvalStatsMetric-{suffix}",
        organization=org,
        workspace=ws,
        dataset=dataset,
        template=template,
        config={"mapping": {}},
        user=user,
    )
    col = Column.objects.create(
        name="ScoreCol",
        data_type=DataTypeChoices.FLOAT.value,
        source=SourceChoices.EVALUATION.value,
        source_id=str(metric.id),
        dataset=dataset,
    )
    row = Row.objects.create(dataset=dataset, order=1)
    Cell.objects.create(
        dataset=dataset,
        row=row,
        column=col,
        value="0.9",
        status=CellStatus.PASS.value,
    )
    return org, ws, user, dataset, template, metric


@pytest.mark.django_db
class TestDatasetEvalStatsScope:
    def test_cross_org_caller_gets_404_and_sql_never_runs(self):
        _, _, _, dataset_a, _, _ = _create_org_user_dataset("org-a")
        _, ws_b, user_b, _, _, _ = _create_org_user_dataset("org-b")

        client = APIClient()
        client.force_authenticate(user=user_b)

        with patch(
            "model_hub.views.eval_runner.get_eval_stats",
            return_value={"result": []},
        ) as mock_stats:
            response = client.get(
                f"/model-hub/dataset/{dataset_a.id}/eval-stats/",
                HTTP_X_WORKSPACE_ID=str(ws_b.id),
            )

        assert response.status_code == status.HTTP_404_NOT_FOUND
        mock_stats.assert_not_called()

    def test_cross_workspace_caller_gets_404(self):
        org_a, _, user_a, dataset_a, _, _ = _create_org_user_dataset("ws-a")
        ws_b = Workspace.objects.create(
            name="EvalStatsWS-other",
            organization=org_a,
            is_default=False,
        )
        WorkspaceMembership.objects.create(
            user=user_a,
            workspace=ws_b,
            role=OrganizationRoles.WORKSPACE_MEMBER,
        )

        factory = APIRequestFactory()
        request = factory.get(
            f"/model-hub/dataset/{dataset_a.id}/eval-stats/",
            HTTP_X_WORKSPACE_ID=str(ws_b.id),
        )
        force_authenticate(request, user=user_a)
        request.organization = org_a
        request.workspace = ws_b

        with patch(
            "model_hub.views.eval_runner.get_eval_stats",
            return_value={"result": []},
        ) as mock_stats:
            response = DatasetEvalStatsView.as_view()(
                request, dataset_id=str(dataset_a.id)
            )

        assert response.status_code == status.HTTP_404_NOT_FOUND
        mock_stats.assert_not_called()

    def test_no_workspace_non_admin_caller_gets_404(self):
        org_a, _, _, dataset_a, _, _ = _create_org_user_dataset("nows-a")
        member_user = User.objects.create_user(
            email="evalstats-nows-member@example.com",
            password="testpassword123",
            organization=org_a,
        )

        client = APIClient()
        client.force_authenticate(user=member_user)

        with patch(
            "model_hub.views.eval_runner.get_eval_stats", return_value={"result": []}
        ) as mock_stats:
            response = client.get(f"/model-hub/dataset/{dataset_a.id}/eval-stats/")

        assert response.status_code == status.HTTP_404_NOT_FOUND
        mock_stats.assert_not_called()

    def test_sql_query_handler_filters_by_organization_id(self):
        org_a, _, _, dataset_a, template_a, metric_a = _create_org_user_dataset("sql-a")
        org_b = Organization.objects.create(name="EvalStatsOrg-sql-b")

        own_rows = SQLQueryHandler.get_cells_percentile_distribution(
            dataset_id=str(dataset_a.id),
            eval_template_id=str(template_a.id),
            user_eval_metric_ids=[str(metric_a.id)],
            organization_id=str(org_a.id),
        )
        other_rows = SQLQueryHandler.get_cells_percentile_distribution(
            dataset_id=str(dataset_a.id),
            eval_template_id=str(template_a.id),
            user_eval_metric_ids=[str(metric_a.id)],
            organization_id=str(org_b.id),
        )
        assert len(own_rows) == 1
        assert other_rows == []
