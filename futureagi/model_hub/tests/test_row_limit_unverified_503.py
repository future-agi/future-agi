"""Tests for transient row-limit verification failure returning 503 instead of a plan-limit refusal."""

from unittest.mock import MagicMock, patch

from rest_framework import status

from ee.usage.utils.usage_entries import check_if_row_limit_reached
from model_hub.views.utils.dataset_limit import dataset_row_add_refusal
from tfc.constants.api_calls import APICallStatusChoices


def test_check_if_row_limit_reached_exception_returns_unverified():
    org = MagicMock(id="org-1")
    with (
        patch(
            "ee.usage.utils.usage_entries.DeploymentMode.is_cloud", return_value=True
        ),
        patch(
            "ee.usage.utils.usage_entries.create_organization_subscription_if_not_exists",
            side_effect=RuntimeError("db timeout"),
        ),
    ):
        allowed, detail = check_if_row_limit_reached(org, 100)
    assert allowed is False
    assert detail.get("unverified") is True


def test_dataset_row_add_refusal_returns_503_when_unverified_and_refuses_real_limit():
    unverified = dataset_row_add_refusal(None)
    assert unverified is not None
    assert unverified.status_code == status.HTTP_503_SERVICE_UNAVAILABLE

    real_limit_entry = MagicMock(status=APICallStatusChoices.RESOURCE_LIMIT.value)
    real_refusal = dataset_row_add_refusal(real_limit_entry)
    assert real_refusal is not None
    assert real_refusal.status_code == status.HTTP_403_FORBIDDEN

    ok_entry = MagicMock(status=APICallStatusChoices.PROCESSING.value)
    assert dataset_row_add_refusal(ok_entry) is None
