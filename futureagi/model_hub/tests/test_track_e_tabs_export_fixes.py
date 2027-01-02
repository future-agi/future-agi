from types import SimpleNamespace
from unittest.mock import patch

import pytest

from model_hub.views.dataset_optimization import DatasetOptimizationViewSet
from tfc.capabilities.tests.optimization_fixtures import (
    optimization_license as optimization_license,
)
from tfc.ee_gating import EEFeature, check_ee_feature


@pytest.mark.usefixtures("optimization_license")
def test_licensed_optimization_create_checks_the_request_organization() -> None:
    view = DatasetOptimizationViewSet()
    view.action = "create"
    request = SimpleNamespace(organization=SimpleNamespace(id="org-a"))
    with (
        patch("rest_framework.views.APIView.initial"),
        patch("tfc.ee_loader.has_ee", return_value=True),
        patch("tfc.ee_gating.check_ee_feature", wraps=check_ee_feature) as check,
    ):
        view.initial(request)
    check.assert_called_once_with(EEFeature.OPTIMIZATION, org_id="org-a")
