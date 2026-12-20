"""Regression tests for marketplace/WebAuthn log redaction, GCP token causes, and IDNA email normalization."""

import base64
import json
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from django.test import override_settings

from accounts import gcp_marketplace_utils
from accounts.gcp_marketplace_utils import (
    MarketplaceTokenError,
    _unverified_audience,
    verify_marketplace_token,
)
from accounts.models.user import CustomUserManager
from accounts.services.aws_marketplace import AWSMarketplaceService
from accounts.views.webauthn_views import PasskeyRegisterOptionsView


def _unsigned_jwt(payload: dict) -> str:
    header = (
        base64.urlsafe_b64encode(json.dumps({"alg": "none"}).encode())
        .rstrip(b"=")
        .decode()
    )
    body = base64.urlsafe_b64encode(json.dumps(payload).encode()).rstrip(b"=").decode()
    return f"{header}.{body}."


def test_gcp_verify_marketplace_token_sets_fixed_cause_codes():
    token = _unsigned_jwt({"aud": "https://wrong.example.com", "iss": "other"})
    assert _unverified_audience(token) == "https://wrong.example.com"

    with override_settings(
        GCP_MARKETPLACE_TOKEN_AUDIENCES="",
        BASE_URL="",
        APP_URL="",
    ):
        with pytest.raises(MarketplaceTokenError) as exc_info:
            verify_marketplace_token(token)
        assert exc_info.value.cause == "no_audience"

    with (
        override_settings(
            GCP_MARKETPLACE_TOKEN_AUDIENCES="https://expected.example.com"
        ),
        patch(
            "google.oauth2.id_token.verify_token",
            side_effect=ValueError("Token has wrong audience"),
        ),
    ):
        with pytest.raises(MarketplaceTokenError) as exc_info:
            verify_marketplace_token(token)
        assert exc_info.value.cause == "audience"

    with (
        override_settings(
            GCP_MARKETPLACE_TOKEN_AUDIENCES="https://expected.example.com"
        ),
        patch(
            "google.oauth2.id_token.verify_token",
            return_value={"iss": "https://wrong-issuer.example.com", "sub": "acct-1"},
        ),
    ):
        with pytest.raises(MarketplaceTokenError) as exc_info:
            verify_marketplace_token(token)
        assert exc_info.value.cause == "issuer"

    with (
        override_settings(
            GCP_MARKETPLACE_TOKEN_AUDIENCES="https://expected.example.com"
        ),
        patch(
            "google.oauth2.id_token.verify_token",
            return_value={"iss": gcp_marketplace_utils.GCP_ISSUER},
        ),
    ):
        with pytest.raises(MarketplaceTokenError) as exc_info:
            verify_marketplace_token(token)
        assert exc_info.value.cause == "subject"


def test_aws_marketplace_logs_never_leak_exception_text():
    secret = "SYNTHETIC-SECRET-AWS-999"
    svc = object.__new__(AWSMarketplaceService)
    svc.marketplace_entitlement = MagicMock()
    svc.marketplace_entitlement.get_entitlements.side_effect = RuntimeError(secret)
    svc.marketplace_metering = MagicMock()
    svc.marketplace_metering.batch_meter_usage.side_effect = RuntimeError(secret)

    with patch("accounts.services.aws_marketplace.logger") as mock_logger:
        assert svc.get_customer_entitlements("cust-1", "prod-1") == []
        assert svc.batch_meter_usage("prod-1", []) is False
        for call in mock_logger.error.call_args_list:
            assert secret not in repr(call)


def test_webauthn_views_logs_never_leak_exception_text():
    secret = "SYNTHETIC-SECRET-WEBAUTHN-888"
    view = PasskeyRegisterOptionsView()
    request = SimpleNamespace(
        method="POST", data={}, query_params={}, user=SimpleNamespace(id="u-1")
    )

    with (
        patch(
            "accounts.views.webauthn_views.get_registration_options",
            side_effect=RuntimeError(secret),
        ),
        patch("accounts.views.webauthn_views.logger") as mock_logger,
    ):
        resp = view.post(request)
        assert resp.status_code == 400
        mock_logger.exception.assert_not_called()
        for call in mock_logger.warning.call_args_list:
            assert secret not in repr(call)


def test_gcp_marketplace_utils_logs_never_leak_exception_text():
    secret = "SYNTHETIC-SECRET-GCP-777"
    fake_account = SimpleNamespace(procurement_account_id="acct-123")

    with (
        patch(
            "accounts.gcp_marketplace_utils.gcp_procurement.iter_entitlements",
            side_effect=RuntimeError(secret),
        ),
        patch("accounts.gcp_marketplace_utils.logger") as mock_logger,
    ):
        assert (
            gcp_marketplace_utils._sync_pending_entitlements_from_google(fake_account)
            == 0
        )
        mock_logger.exception.assert_not_called()
        for call in mock_logger.warning.call_args_list:
            assert secret not in repr(call)


def test_normalize_email_refuses_folding_domain_and_idna_normalizes_mixed_case():
    # Kelvin sign U+212A folds to ASCII 'k' under .lower() — must be refused.
    with pytest.raises(ValueError, match="folding"):
        CustomUserManager.normalize_email("user@example\u212a.com")

    # Mixed-case non-ASCII domain normalizes consistently to punycode.
    upper = CustomUserManager.normalize_email("Alice@MÜNCHEN.DE")
    lower = CustomUserManager.normalize_email("Alice@münchen.de")
    assert upper == lower == "Alice@xn--mnchen-3ya.de"

    # Ordinary ASCII domains still lowercase cleanly.
    assert CustomUserManager.normalize_email("Bob@Example.COM") == "Bob@example.com"
