"""Regression tests for OME-1834 AC5 residuals D7 (OSS optimization gate) and
X5 (SyntheticDataCredentialsError structured 4xx handling).
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import patch

import pytest
from rest_framework import status

from ee.agenthub.synthetic_data_agent.provider_resolver import (
    MISSING_SYNTHETIC_CREDENTIALS_MESSAGE,
)
from model_hub.models.develop_dataset import Dataset
from model_hub.views.dataset_optimization import DatasetOptimizationViewSet
from tfc.capabilities import service as capability_service
from tfc.capabilities import testing as capability_testing
from tfc.licensing.types import (
    DenialReason,
    DeploymentFlavor,
    DeploymentLocation,
)

preserve_capability_service = capability_testing.preserve_capability_service


@pytest.mark.django_db
def test_d7_oss_optimization_create_refused_with_clear_ee_error(
    auth_client, preserve_capability_service
):
    capability_service.configure(
        flavor=DeploymentFlavor.OSS,
        location=DeploymentLocation.SELF_HOSTED,
        license_resolver=None,
        cloud_plan_resolver=None,
    )

    with patch.object(DatasetOptimizationViewSet, "perform_create") as perform_create:
        response = auth_client.post(
            "/model-hub/dataset-optimization/",
            {},
            format="json",
        )

    assert response.status_code == status.HTTP_402_PAYMENT_REQUIRED
    body = response.json()
    assert body["status"] is False
    assert body["error"]["code"] == DenialReason.EE_CODE_UNAVAILABLE.value
    message = (body["error"].get("message") or "").lower()
    assert "enterprise" in message or "ee" in message
    perform_create.assert_not_called()


@pytest.mark.django_db
def test_d7_missing_ee_packages_refused_with_clear_ee_error(
    auth_client, monkeypatch
):
    monkeypatch.setattr("tfc.ee_loader.has_ee", lambda module: False)

    with patch.object(DatasetOptimizationViewSet, "perform_create") as perform_create:
        response = auth_client.post(
            "/model-hub/dataset-optimization/",
            {},
            format="json",
        )

    assert response.status_code == status.HTTP_402_PAYMENT_REQUIRED
    body = response.json()
    assert body["status"] is False
    assert body["error"]["code"] == DenialReason.EE_CODE_UNAVAILABLE.value
    message = (body["error"].get("message") or "").lower()
    assert "enterprise" in message or "ee" in message
    perform_create.assert_not_called()


@pytest.mark.django_db
def test_x5_create_synthetic_dataset_returns_structured_400_on_missing_credentials(
    auth_client, monkeypatch
):
    for var in (
        "GOOGLE_APPLICATION_CREDENTIALS",
        "GOOGLE_CLOUD_PROJECT",
        "OPENROUTER_API_KEY",
        "OPENAI_API_KEY",
        "ANTHROPIC_API_KEY",
    ):
        monkeypatch.delenv(var, raising=False)

    monkeypatch.setattr(
        "ee.usage.services.entitlements.Entitlements.check_feature",
        lambda *args, **kwargs: SimpleNamespace(allowed=True, reason=""),
    )
    queued_tasks = []
    monkeypatch.setattr(
        "model_hub.views.datasets.create.synthetic.create_synthetic_dataset.delay",
        lambda *args, **kwargs: queued_tasks.append((args, kwargs)),
    )

    payload = {
        "num_rows": 10,
        "columns": [
            {
                "name": "question",
                "data_type": "text",
                "description": "User question",
                "property": "question",
            }
        ],
        "dataset": {
            "name": "No Creds Synthetic Dataset",
            "description": "Dataset",
            "objective": "Generate rows",
            "patterns": "",
        },
    }
    response = auth_client.post(
        "/model-hub/develops/create-synthetic-dataset/",
        payload,
        format="json",
    )

    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
    body = response.json()
    assert body["status"] is False
    assert body["type"] == "validation_error"
    assert body["code"] == "SYNTHETIC_DATA_CREDENTIALS_REQUIRED"
    assert body["detail"] == MISSING_SYNTHETIC_CREDENTIALS_MESSAGE
    assert queued_tasks == []
    assert not Dataset.no_workspace_objects.filter(
        name="No Creds Synthetic Dataset"
    ).exists()
