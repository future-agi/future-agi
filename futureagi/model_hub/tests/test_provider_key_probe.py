"""Tests for save-time provider API key probing and ApiKeyViewSet error handling."""

from __future__ import annotations

import threading
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

import pytest
import requests

from model_hub.utils.provider_key_probe import (
    KEY_FORBIDDEN_MESSAGE,
    KEY_MALFORMED_MESSAGE,
    KEY_REJECTED_MESSAGE,
    ProviderKeyValidationError,
    key_rejected_as_bad_request,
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
        assert (
            validate_provider_api_key("anthropic", "sk-ant-timeout") == "not_verified"
        )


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


_GET = "model_hub.utils.provider_key_probe.requests.get"


@pytest.mark.parametrize(
    "provider,url",
    [
        ("huggingface", "https://huggingface.co/api/whoami-v2"),
        ("perplexity", "https://api.perplexity.ai/orchestrator/v1/models"),
        ("vercel", "https://ai-gateway.vercel.sh/v1/credits"),
    ],
)
def test_the_key_is_checked_where_the_provider_checks_keys(settings, provider, url):
    settings.VALIDATE_PROVIDER_KEYS_ON_SAVE = True
    with patch(_GET, return_value=SimpleNamespace(status_code=401)) as asked:
        with pytest.raises(ProviderKeyValidationError, match=KEY_REJECTED_MESSAGE):
            validate_provider_api_key(provider, "a-wrong-key")
    assert asked.call_args.args == (url,)

    with patch(_GET, return_value=SimpleNamespace(status_code=200)):
        assert validate_provider_api_key(provider, "a-key") == "verified"

    # Hugging Face may forbid the identity endpoint for a usable key; Perplexity
    # and Vercel treat 403 as an authenticated response from their probe endpoint.
    with patch(_GET, return_value=SimpleNamespace(status_code=403)):
        expected = "not_verified" if provider == "huggingface" else "verified"
        assert validate_provider_api_key(provider, "a-key") == expected


def test_a_400_of_xai_refuses_the_key_only_when_it_names_the_key(settings):
    settings.VALIDATE_PROVIDER_KEYS_ON_SAVE = True
    answer = MagicMock(status_code=400)
    answer.json.return_value = {
        "code": "invalid-argument",
        "error": "Incorrect API key provided. You can obtain an API key from "
        "https://console.x.ai.",
    }
    with patch(_GET, return_value=answer):
        with pytest.raises(ProviderKeyValidationError, match=KEY_REJECTED_MESSAGE):
            validate_provider_api_key("xai", "a-wrong-key")

    answer.json.return_value = {"error": "The model list is not available."}
    with patch(_GET, return_value=answer):
        assert validate_provider_api_key("xai", "a-key") == "not_verified"


def test_a_provider_that_does_not_answer_holds_the_save_for_one_limit(settings):
    settings.VALIDATE_PROVIDER_KEYS_ON_SAVE = True
    end = threading.Event()

    def silent(*_args, **_kwargs):
        end.wait(30)
        raise requests.exceptions.ConnectTimeout("no answer")

    try:
        with (
            patch(_GET, side_effect=silent),
            patch("model_hub.utils.provider_key_probe._PROBE_TIMEOUT_SECONDS", 0.05),
        ):
            assert validate_provider_api_key("huggingface", "a-key") == "not_verified"
        assert not end.is_set()
    finally:
        end.set()


@pytest.mark.parametrize(
    "body, rejected",
    [
        ({"error": "Incorrect API key provided: ab***"}, True),
        ({"error": {"message": "Incorrect API key provided: ab***"}}, True),
        ({"error": {"message": "Invalid API key"}}, True),
        ({"error": {"message": "API key not valid. Please pass one."}}, True),
        ({"error": {"details": [{"reason": "API_KEY_INVALID"}]}}, True),
        ({"error": {"message": "Unknown model", "details": [None, "x"]}}, False),
        ({"error": {"message": {"text": "Incorrect API key provided"}}}, False),
        ({"error": None}, False),
        (["Incorrect API key provided"], False),
    ],
)
def test_a_400_names_the_key_or_says_nothing_about_it(body, rejected):
    answer = Mock(status_code=400)
    answer.json.return_value = body
    assert key_rejected_as_bad_request(answer) is rejected
    answer.json.assert_called_once_with()
    answer.status_code = 500
    assert key_rejected_as_bad_request(answer) is False


@pytest.mark.parametrize("error", [ValueError, RecursionError])
def test_a_400_that_cannot_be_read_is_no_rejection(error):
    answer = Mock(status_code=400)
    answer.json.side_effect = error
    assert key_rejected_as_bad_request(answer) is False


@pytest.mark.parametrize("status_code", [500, 503])
@pytest.mark.parametrize("provider", ["perplexity", "vercel"])
def test_a_provider_that_fails_does_not_verify_the_key(settings, provider, status_code):
    settings.VALIDATE_PROVIDER_KEYS_ON_SAVE = True
    with patch(_GET, return_value=SimpleNamespace(status_code=status_code)):
        assert validate_provider_api_key(provider, "a-key") == "not_verified"
