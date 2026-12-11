"""Tests for save-time provider API key probing and chained provider error classification."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import patch

import litellm
import pytest
import requests

from model_hub.utils.provider_key_probe import (
    KEY_FORBIDDEN_MESSAGE,
    KEY_MALFORMED_MESSAGE,
    KEY_PROBE_UNREACHABLE_MESSAGE,
    KEY_REJECTED_MESSAGE,
    ProviderKeyValidationError,
    should_validate_provider_keys_on_save,
    validate_provider_api_key,
)
from model_hub.utils.run_prompt_errors import classify_safe_provider_error


def _fake_resp(status_code: int, json_body=None):
    return SimpleNamespace(
        status_code=status_code,
        json=(lambda: json_body) if json_body is not None else (lambda: {}),
    )


def test_should_validate_provider_keys_honors_env_off_switch(monkeypatch, settings):
    settings.TESTING = False
    if hasattr(settings, "VALIDATE_PROVIDER_KEYS_ON_SAVE"):
        delattr(settings, "VALIDATE_PROVIDER_KEYS_ON_SAVE")

    monkeypatch.setenv("VALIDATE_PROVIDER_KEYS_ON_SAVE", "false")
    assert should_validate_provider_keys_on_save() is False

    monkeypatch.setenv("VALIDATE_PROVIDER_KEYS_ON_SAVE", "0")
    assert should_validate_provider_keys_on_save() is False

    monkeypatch.setenv("VALIDATE_PROVIDER_KEYS_ON_SAVE", "true")
    assert should_validate_provider_keys_on_save() is True

    monkeypatch.delenv("VALIDATE_PROVIDER_KEYS_ON_SAVE", raising=False)
    assert should_validate_provider_keys_on_save() is True


def test_validate_provider_api_key_rejects_invalid_and_accepts_valid(settings):
    settings.VALIDATE_PROVIDER_KEYS_ON_SAVE = True

    with patch(
        "model_hub.utils.provider_key_probe.requests.get",
        return_value=_fake_resp(200),
    ) as mock_get:
        validate_provider_api_key("openai", "valid-test-key-value")
        assert mock_get.call_args.kwargs["allow_redirects"] is False
        assert mock_get.call_args.args[0] == "https://api.openai.com/v1/models"

    with patch(
        "model_hub.utils.provider_key_probe.requests.get",
        return_value=_fake_resp(401),
    ):
        with pytest.raises(ProviderKeyValidationError) as exc_info:
            validate_provider_api_key("openai", "invalid-test-key-value")
        assert str(exc_info.value) == KEY_REJECTED_MESSAGE
        assert exc_info.value.code == "provider_authentication_failed"

    with patch(
        "model_hub.utils.provider_key_probe.requests.get",
        return_value=_fake_resp(403),
    ):
        with pytest.raises(ProviderKeyValidationError) as exc_info:
            validate_provider_api_key("anthropic", "forbidden-test-key-value")
        assert str(exc_info.value) == KEY_FORBIDDEN_MESSAGE

    # Google 400 API_KEY_INVALID payload must be treated as rejected.
    with patch(
        "model_hub.utils.provider_key_probe.requests.get",
        return_value=_fake_resp(
            400, {"error": {"details": [{"reason": "API_KEY_INVALID"}]}}
        ),
    ):
        with pytest.raises(ProviderKeyValidationError) as exc_info:
            validate_provider_api_key("gemini", "bad-google-key")
        assert str(exc_info.value) == KEY_REJECTED_MESSAGE

    # Deepgram 403 indicates valid key lacking project:read scope.
    with patch(
        "model_hub.utils.provider_key_probe.requests.get",
        return_value=_fake_resp(403),
    ):
        validate_provider_api_key("deepgram", "valid-scoped-deepgram-key")

    # Network failure raises typed unreachable error.
    with patch(
        "model_hub.utils.provider_key_probe.requests.get",
        side_effect=requests.exceptions.Timeout("timed out"),
    ):
        with pytest.raises(ProviderKeyValidationError) as exc_info:
            validate_provider_api_key("openrouter", "timeout-key-value")
        assert str(exc_info.value) == KEY_PROBE_UNREACHABLE_MESSAGE
        assert exc_info.value.code == "provider_unreachable"


def test_validate_provider_api_key_rejects_control_chars_and_skips_when_disabled(
    monkeypatch, settings
):
    with pytest.raises(ProviderKeyValidationError) as exc_info:
        validate_provider_api_key("openai", "bad\nheader-injection")
    assert str(exc_info.value) == KEY_MALFORMED_MESSAGE

    settings.VALIDATE_PROVIDER_KEYS_ON_SAVE = False
    with patch("model_hub.utils.provider_key_probe.requests.get") as mock_get:
        validate_provider_api_key("openai", "airgapped-key-value")
        mock_get.assert_not_called()


def test_classify_safe_provider_error_unwraps_chained_litellm_errors():
    inner_auth = litellm.AuthenticationError(
        message="Incorrect API key provided",
        llm_provider="openai",
        model="gpt-4o-mini",
    )
    try:
        try:
            raise inner_auth
        except Exception as exc:
            raise RuntimeError("wrapper failed") from exc
    except Exception as wrapped:
        msg = classify_safe_provider_error(wrapped)

    assert msg is not None
    assert "rejected the API key" in msg

    inner_rate = litellm.RateLimitError(
        message="Rate limit exceeded",
        llm_provider="anthropic",
        model="claude-3-5-sonnet",
    )
    try:
        try:
            raise inner_rate
        except Exception as exc:
            raise RuntimeError("outer wrapper") from exc
    except Exception as wrapped_rate:
        msg_rate = classify_safe_provider_error(wrapped_rate)

    assert msg_rate is not None
    assert "rate limit" in msg_rate.lower()

    # Arbitrary internal errors stay private (return None).
    assert classify_safe_provider_error(RuntimeError("internal db failure")) is None
