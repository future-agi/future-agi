"""Regression tests for dataset/score HTTP status codes (404, 403, 500 vs 400)."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from django.core.exceptions import ValidationError
from django.http import Http404
from rest_framework.request import Request
from rest_framework.test import APIRequestFactory

from model_hub.views.develop_dataset import DeleteColumnView
from model_hub.views.run_prompt import DatasetRunPromptStatsView
from model_hub.views.scores import ScoreViewSet
from tfc.constants.roles import OrganizationRoles


class TestDeleteColumnStatusCode:
    def test_missing_dataset_or_column_raises_http404_not_500(self):
        rf = APIRequestFactory()
        request = rf.delete("/model-hub/develops/ds/delete_column/col/")
        request.user = MagicMock(is_authenticated=True)

        view = DeleteColumnView()
        with (
            patch(
                "model_hub.views.develop_dataset.get_object_or_404",
                side_effect=Http404("Column not found"),
            ),
            pytest.raises(Http404),
        ):
            view.delete(
                request, dataset_id=str(uuid.uuid4()), column_id=str(uuid.uuid4())
            )


class TestDatasetRunPromptStatsStatusCodes:
    def test_validation_error_returns_400(self):
        rf = APIRequestFactory()
        org_id = uuid.uuid4()
        request = Request(rf.get("/model-hub/run-prompts/stats/"))
        request.organization = SimpleNamespace(id=org_id)
        request.user = MagicMock(is_authenticated=True)
        dataset = SimpleNamespace(id=uuid.uuid4(), organization_id=org_id)

        view = DatasetRunPromptStatsView()
        with (
            patch("model_hub.services.dataset_permissions.enforce_dataset_operation"),
            patch("model_hub.views.run_prompt.Dataset.objects.filter") as mock_ds,
            patch(
                "model_hub.views.run_prompt.RunPrompter.objects.filter",
                side_effect=ValidationError("invalid dataset_id"),
            ),
        ):
            mock_ds.return_value.first.return_value = dataset
            response = view.get(request, dataset_id=str(dataset.id))

        assert response.status_code == 400

    def test_unexpected_exception_returns_500_not_400(self):
        rf = APIRequestFactory()
        org_id = uuid.uuid4()
        request = Request(rf.get("/model-hub/run-prompts/stats/"))
        request.organization = SimpleNamespace(id=org_id)
        request.user = MagicMock(is_authenticated=True)
        dataset = SimpleNamespace(id=uuid.uuid4(), organization_id=org_id)

        view = DatasetRunPromptStatsView()
        with (
            patch("model_hub.services.dataset_permissions.enforce_dataset_operation"),
            patch("model_hub.views.run_prompt.Dataset.objects.filter") as mock_ds,
            patch(
                "model_hub.views.run_prompt.RunPrompter.objects.filter",
                side_effect=RuntimeError("database unreachable"),
            ),
        ):
            mock_ds.return_value.first.return_value = dataset
            response = view.get(request, dataset_id=str(dataset.id))

        assert response.status_code == 500


class TestScoreDestroyStatusCode:
    def test_non_owner_non_admin_gets_403_forbidden_not_400(self):
        rf = APIRequestFactory()
        request = rf.delete("/model-hub/scores/1/")
        request.organization = MagicMock()
        request.user = MagicMock(pk=uuid.uuid4())
        request.user.get_role_in_org.return_value = OrganizationRoles.MEMBER

        score_pk = uuid.uuid4()
        score = SimpleNamespace(
            pk=score_pk,
            annotator_id=uuid.uuid4(),
            label_id=uuid.uuid4(),
            source_type="dataset_row",
            row_id=None,
            trace_id=None,
            observation_span_id=None,
            trace_session_id=None,
            queue_item_id=None,
        )

        viewset = ScoreViewSet()
        viewset.request = request
        with (
            patch("model_hub.services.dataset_permissions.enforce_dataset_operation"),
            patch(
                "model_hub.views.scores.resolve_org_role",
                return_value=OrganizationRoles.MEMBER,
            ),
            patch.object(
                viewset,
                "get_queryset",
                return_value=MagicMock(get=MagicMock(return_value=score)),
            ),
            patch(
                "model_hub.views.scores.Score.objects.get",
                return_value=score,
            ),
        ):
            response = viewset.destroy(request, pk=str(score_pk))

        assert response.status_code == 403
