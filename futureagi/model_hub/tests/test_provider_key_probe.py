"""Tests for save-time provider API key probing and ApiKeyViewSet error handling."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
import requests

from model_hub.utils.provider_key_probe import (
    KEY_FORBIDDEN_MESSAGE,
    KEY_MALFORMED_MESSAGE,
    KEY_PROBE_UNREACHABLE_MESSAGE,
    KEY_REJECTED_MESSAGE,
    ProviderKeyValidationError,
    validate_provider_api_key,
)


def test_validate_provider_api_key_rejects_malformed_keys():
    for bad in ("", "   ", "sk-bad\nnewline", "sk-bad\x00null"):
        with pytest.raises(ProviderKeyValidationError, match=KEY_MALFORMED_MESSAGE):
            validate_provider_api_key("openai", bad)


def test_validate_provider_api_key_accepts_200_and_openrouter_auth_endpoint(settings):
    settings.VALIDATE_PROVIDER_KEYS_ON_SAVE = True
    fake_resp = SimpleNamespace(status_code=200)

    with patch(
        "model_hub.utils.provider_key_probe.requests.get", return_value=fake_resp
    ) as mock_get:
        validate_provider_api_key("openrouter", "sk-or-valid-key")

    mock_get.assert_called_once()
    args, kwargs = mock_get.call_args
    assert args[0] == "https://openrouter.ai/api/v1/auth/key"
    assert kwargs["headers"] == {"Authorization": "Bearer sk-or-valid-key"}
    assert kwargs["allow_redirects"] is False


def test_validate_provider_api_key_rejects_401_403_google_400_and_network_error(
    settings,
):
    settings.VALIDATE_PROVIDER_KEYS_ON_SAVE = True

    with patch(
        "model_hub.utils.provider_key_probe.requests.get",
        return_value=SimpleNamespace(status_code=401),
    ):
        with pytest.raises(ProviderKeyValidationError, match=KEY_REJECTED_MESSAGE):
            validate_provider_api_key("openai", "sk-invalid")

    with patch(
        "model_hub.utils.provider_key_probe.requests.get",
        return_value=SimpleNamespace(status_code=403),
    ):
        with pytest.raises(ProviderKeyValidationError, match=KEY_FORBIDDEN_MESSAGE):
            validate_provider_api_key("openai", "sk-forbidden")

    google_bad = MagicMock(status_code=400)
    google_bad.json.return_value = {
        "error": {
            "details": [{"reason": "API_KEY_INVALID"}],
            "message": "API key not valid.",
        }
    }
    with patch(
        "model_hub.utils.provider_key_probe.requests.get", return_value=google_bad
    ):
        with pytest.raises(ProviderKeyValidationError, match=KEY_REJECTED_MESSAGE):
            validate_provider_api_key("gemini", "AIza-invalid")

    with patch(
        "model_hub.utils.provider_key_probe.requests.get",
        side_effect=requests.exceptions.Timeout("timed out"),
    ):
        with pytest.raises(
            ProviderKeyValidationError, match=KEY_PROBE_UNREACHABLE_MESSAGE
        ):
            validate_provider_api_key("anthropic", "sk-ant-timeout")


def test_validate_provider_api_key_allows_deepgram_403_and_skips_when_disabled(
    settings,
):
    settings.VALIDATE_PROVIDER_KEYS_ON_SAVE = True
    with patch(
        "model_hub.utils.provider_key_probe.requests.get",
        return_value=SimpleNamespace(status_code=403),
    ):
        validate_provider_api_key("deepgram", "dg-valid-limited")

    settings.VALIDATE_PROVIDER_KEYS_ON_SAVE = False
    with patch(
        "model_hub.utils.provider_key_probe.requests.get",
        side_effect=AssertionError("should not probe when disabled"),
    ):
        validate_provider_api_key("openai", "sk-test-disabled")


def test_validate_provider_api_key_honors_env_disable_and_google_header(
    settings, monkeypatch
):
    settings.VALIDATE_PROVIDER_KEYS_ON_SAVE = True
    monkeypatch.setenv("VALIDATE_PROVIDER_KEYS_ON_SAVE", "false")
    with patch(
        "model_hub.utils.provider_key_probe.requests.get",
        side_effect=AssertionError("env disable must skip network probe"),
    ):
        validate_provider_api_key("openai", "sk-offline-ok")

    monkeypatch.delenv("VALIDATE_PROVIDER_KEYS_ON_SAVE", raising=False)
    with patch(
        "model_hub.utils.provider_key_probe.requests.get",
        return_value=SimpleNamespace(status_code=200),
    ) as mock_get:
        validate_provider_api_key("gemini", "AIza-header-only")

    args, kwargs = mock_get.call_args
    assert "AIza-header-only" not in args[0]
    assert kwargs["params"] is None
    assert kwargs["headers"] == {"x-goog-api-key": "AIza-header-only"}
