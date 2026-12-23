"""Workspace-scope authorization tests for dataset comparison endpoints."""

from __future__ import annotations

from unittest.mock import patch

import pytest
from rest_framework.test import APIRequestFactory, force_authenticate

from accounts.models.workspace import Workspace
from model_hub.models.choices import StatusType
from model_hub.models.develop_dataset import Dataset
from model_hub.models.evals_metric import EvalTemplate, UserEvalMetric
from model_hub.views import develop_dataset as views


def _make_request(user, org, workspace, method: str, payload: dict):
    factory = APIRequestFactory()
    fn = getattr(factory, method)
    request = fn("/test-compare/", payload, format="json")
    force_authenticate(request, user=user)
    request.organization = org
    request.workspace = workspace
    return request


@pytest.mark.django_db
class TestComparisonWorkspaceScope:
    def test_start_evals_process_rejects_foreign_workspace_dataset(
        self, user, organization, workspace
    ):
        private_ws = Workspace.objects.create(
            name="Private Workspace",
            organization=organization,
            is_default=False,
            is_active=True,
            created_by=user,
        )
        own_ds = Dataset.no_workspace_objects.create(
            name="own-ds",
            organization=organization,
            workspace=workspace,
            column_order=[],
            column_config={},
        )
        private_ds = Dataset.no_workspace_objects.create(
            name="private-ds",
            organization=organization,
            workspace=private_ws,
            column_order=[],
            column_config={},
        )
        template = EvalTemplate.no_workspace_objects.create(
            name="cmp-scope-tpl",
            organization=organization,
            workspace=workspace,
            config={"eval_type_id": "CustomPromptEvaluator", "required_keys": []},
        )
        private_metric = UserEvalMetric.no_workspace_objects.create(
            name="shared-eval",
            dataset=private_ds,
            organization=organization,
            template=template,
            status=StatusType.COMPLETED.value,
        )

        request = _make_request(
            user,
            organization,
            workspace,
            "post",
            {
                "dataset_ids": [str(own_ds.id), str(private_ds.id)],
                "user_eval_names": ["shared-eval"],
            },
        )
        response = views.CompareDatasetsStartEvalsProcess.as_view()(
            request, dataset_id=own_ds.id
        )

        assert response.status_code == 404
        private_metric.refresh_from_db()
        assert private_metric.status == StatusType.COMPLETED.value

    def test_get_compare_evals_list_rejects_foreign_workspace_dataset(
        self, user, organization, workspace
    ):
        private_ws = Workspace.objects.create(
            name="Private List Workspace",
            organization=organization,
            is_default=False,
            is_active=True,
            created_by=user,
        )
        own_ds = Dataset.no_workspace_objects.create(
            name="own-list-ds",
            organization=organization,
            workspace=workspace,
            column_order=[],
            column_config={},
        )
        private_ds = Dataset.no_workspace_objects.create(
            name="private-list-ds",
            organization=organization,
            workspace=private_ws,
            column_order=[],
            column_config={},
        )
        request = _make_request(
            user,
            organization,
            workspace,
            "post",
            {
                "dataset_ids": [str(own_ds.id), str(private_ds.id)],
                "eval_type": "user",
            },
        )
        response = views.GetCompareEvalsListView.as_view()(request)

        assert response.status_code == 404

    def test_compare_datasets_rejects_foreign_workspace_before_creating_cache_dir(
        self, user, organization, workspace, tmp_path
    ):
        private_ws = Workspace.objects.create(
            name="Private Compare Workspace",
            organization=organization,
            is_default=False,
            is_active=True,
            created_by=user,
        )
        own_ds = Dataset.no_workspace_objects.create(
            name="own-cmp-ds",
            organization=organization,
            workspace=workspace,
            column_order=[],
            column_config={},
        )
        private_ds = Dataset.no_workspace_objects.create(
            name="private-cmp-ds",
            organization=organization,
            workspace=private_ws,
            column_order=[],
            column_config={},
        )
        cache_dir = tmp_path / "compare-cache"
        request = _make_request(
            user,
            organization,
            workspace,
            "post",
            {
                "dataset_ids": [str(private_ds.id)],
                "base_column_name": "question",
            },
        )
        with (
            patch.object(views, "get_compare_local_dir", return_value=str(cache_dir)),
            patch.object(views, "start_local_sweeper") as mock_sweeper,
        ):
            response = views.CompareDatasetsView.as_view()(
                request, dataset_id=own_ds.id
            )

        assert response.status_code == 404
        assert not cache_dir.exists()
        mock_sweeper.assert_not_called()

    def test_comparison_in_request_scope_rejects_foreign_base_dataset_id(
        self, user, organization, workspace
    ):
        private_ws = Workspace.objects.create(
            name="Private Meta Workspace",
            organization=organization,
            is_default=False,
            is_active=True,
            created_by=user,
        )
        own_ds = Dataset.no_workspace_objects.create(
            name="own-meta-ds",
            organization=organization,
            workspace=workspace,
            column_order=[],
            column_config={},
        )
        private_ds = Dataset.no_workspace_objects.create(
            name="private-meta-ds",
            organization=organization,
            workspace=private_ws,
            column_order=[],
            column_config={},
        )
        request = _make_request(user, organization, workspace, "get", {})
        metadata = {
            "comparison_datasets": [str(own_ds.id)],
            "base_dataset_id": str(private_ds.id),
        }

        assert views._comparison_in_request_scope(request, metadata) is False
