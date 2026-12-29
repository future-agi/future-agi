"""Regression tests for GCP Marketplace signup disposable-domain check."""

from __future__ import annotations

from unittest.mock import patch

import pytest

from accounts.gcp_marketplace_utils import process_signup


def test_marketplace_signup_rejects_disposable_email_without_name_error():
    with (
        patch(
            "accounts.gcp_marketplace_utils.read_onboarding_token",
            return_value={"procurement_account_id": "proc-123"},
        ),
        pytest.raises(ValueError, match="Disposable email addresses are not accepted"),
    ):
        process_signup(
            onboarding_token="tok-123",
            email="tester@mailinator.com",
            full_name="Test User",
        )


def test_marketplace_signup_allows_non_disposable_domain_past_domain_check():
    with (
        patch(
            "accounts.gcp_marketplace_utils.read_onboarding_token",
            return_value={"procurement_account_id": "proc-missing"},
        ),
        patch(
            "accounts.gcp_marketplace_utils.is_blocked_email_domain",
            return_value=False,
        ),
        patch(
            "accounts.gcp_marketplace_utils.GCPMarketplaceAccount.objects.filter"
        ) as mock_filter,
    ):
        mock_filter.return_value.first.return_value = None
        with pytest.raises(
            ValueError,
            match="Marketplace account is not linked to an organization",
        ):
            process_signup(
                onboarding_token="tok-456",
                email="owner@acme-corp.example",
                full_name="Real Owner",
            )
