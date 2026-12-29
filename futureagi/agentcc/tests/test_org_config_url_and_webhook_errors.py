"""Unit tests for URI-target masking in org config and fixed-text webhook errors."""

from __future__ import annotations

import requests

from agentcc.services.org_config_secrets import (
    ENCRYPTED_SENTINEL,
    mask_org_config_secrets,
)
from agentcc.services.url_safety import WEBHOOK_UNRESOLVABLE_URL_ERROR
from agentcc.services.webhook_delivery import fixed_webhook_error


def test_org_config_secrets_masks_api_base_and_uri_targets():
    section_val = {
        "channels": [
            {
                "name": "pager",
                "type": "webhook",
                "api_base": "https://svcuser:secretpass@api.example.com/v1?api_key=key123",
                "target_uri": "https://hooks.example.com/notify?token=tok456",
                "uri": "https://user:pass2@internal.example.com/path",
            }
        ]
    }
    masked = mask_org_config_secrets("alerting", section_val)
    channel = masked["channels"][0]
    for field_name in ("api_base", "target_uri", "uri"):
        val = channel[field_name]
        assert ENCRYPTED_SENTINEL in val
        for secret in ("secretpass", "key123", "tok456", "pass2"):
            assert secret not in val


def test_fixed_webhook_error_returns_fixed_codes_without_url_or_secret():
    sentinel_url = "https://user:s3cret@hooks.example.com/cb?token=tok999"
    cases = [
        (
            requests.Timeout(f"timed out calling {sentinel_url}"),
            "webhook_request_timeout",
        ),
        (
            requests.exceptions.SSLError(f"cert error for {sentinel_url}"),
            "webhook_tls_error",
        ),
        (
            requests.TooManyRedirects(f"redirect loop {sentinel_url}"),
            "webhook_too_many_redirects",
        ),
        (
            requests.ConnectionError(f"failed {sentinel_url}"),
            "webhook_connection_error",
        ),
        (ConnectionError(f"reset {sentinel_url}"), "webhook_connection_error"),
        (requests.RequestException(f"boom {sentinel_url}"), "webhook_request_error"),
        (ValueError(f"blocked {sentinel_url}"), "webhook_url_rejected"),
        (RuntimeError(f"unexpected {sentinel_url}"), "webhook_delivery_error"),
    ]
    for exc, expected in cases:
        msg = fixed_webhook_error(exc)
        assert msg == expected
        assert "hooks.example.com" not in msg
        assert "s3cret" not in msg
        assert "tok999" not in msg


def test_unresolvable_webhook_error_is_preserved_for_display():
    for exc in (
        ValueError(WEBHOOK_UNRESOLVABLE_URL_ERROR),
        requests.ConnectionError(WEBHOOK_UNRESOLVABLE_URL_ERROR),
    ):
        assert fixed_webhook_error(exc) == WEBHOOK_UNRESOLVABLE_URL_ERROR
