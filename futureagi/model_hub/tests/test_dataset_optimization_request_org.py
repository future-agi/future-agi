"""Cross-organization scope tests for DatasetOptimizationViewSet."""

from types import SimpleNamespace
from unittest.mock import patch

import pytest
from rest_framework.exceptions import PermissionDenied

from model_hub.views.dataset_optimization import DatasetOptimizationViewSet


def test_dataset_optimization_get_queryset_returns_empty_without_request_org():
    view = DatasetOptimizationViewSet()
    view.action = "list"
    view.request = SimpleNamespace(
        organization=None,
        user=SimpleNamespace(organization=SimpleNamespace(id="legacy-org")),
        query_params={},
    )
    with patch(
        "model_hub.views.dataset_optimization.OptimizeDataset.no_workspace_objects.none"
    ) as mock_none:
        mock_none.return_value = "EMPTY_QS"
        assert view.get_queryset() == "EMPTY_QS"
        mock_none.assert_called_once()


def test_dataset_optimization_initial_refuses_without_request_org():
    view = DatasetOptimizationViewSet()
    view.action = "list"
    request = SimpleNamespace(
        organization=None,
        user=SimpleNamespace(organization=SimpleNamespace(id="legacy-org")),
    )
    with (
        patch(
            "rest_framework.viewsets.ModelViewSet.initial",
            return_value=None,
        ),
        pytest.raises(PermissionDenied),
    ):
        view.initial(request)


@pytest.mark.django_db
def test_dataset_optimization_create_refuses_without_request_org():
    view = DatasetOptimizationViewSet()
    view.action = "create"
    request = SimpleNamespace(
        organization=None,
        user=SimpleNamespace(organization=SimpleNamespace(id="legacy-org")),
        data={},
    )
    response = view.create(request)
    assert response.status_code == 403
