"""Regression tests for OME-1798 (C1155): provider key validation on save & prompt error propagation."""

from __future__ import annotations

from inspect import unwrap
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from uuid import uuid4

import litellm
import pytest
import requests
from django.test import override_settings

from model_hub.utils.provider_key_probe import (
    KEY_FORBIDDEN_MESSAGE,
    KEY_MALFORMED_MESSAGE,
    KEY_PROBE_UNREACHABLE_MESSAGE,
    KEY_REJECTED_MESSAGE,
    ProviderKeyValidationError,
    validate_provider_api_key,
)
from model_hub.utils.run_prompt_errors import (
    classify_safe_provider_error,
    get_run_prompt_error_message,
)
from model_hub.views.run_prompt import ApiKeyViewSet


def _fake_response(status_code: int, payload=None):
    resp = MagicMock()
    resp.status_code = status_code
    resp.json.return_value = payload if payload is not None else {}
    return resp


@override_settings(VALIDATE_PROVIDER_KEYS_ON_SAVE=True)
@pytest.mark.parametrize(
    "provider,expected_url,expected_header_key",
    [
        ("openai", "https://api.openai.com/v1/models", "Authorization"),
        ("anthropic", "https://api.anthropic.com/v1/models", "x-api-key"),
        ("openrouter", "https://openrouter.ai/api/v1/auth/key", "Authorization"),
    ],
)
def test_validate_provider_api_key_rejects_401_without_leaking_secret(
    provider, expected_url, expected_header_key
):
    submitted = f"qa-fake-{provider}-not-a-real-key-secret999"
    with patch(
        "model_hub.utils.provider_key_probe.requests.get",
        return_value=_fake_response(
            401, {"error": {"message": f"Invalid key {submitted} on upstream"}}
        ),
    ) as mock_get:
        with pytest.raises(ProviderKeyValidationError) as exc_info:
            validate_provider_api_key(provider, submitted)

    assert str(exc_info.value) == KEY_REJECTED_MESSAGE
    assert submitted not in str(exc_info.value)
    assert "upstream" not in str(exc_info.value)
    call_args = mock_get.call_args
    assert call_args.args[0] == expected_url
    assert call_args.kwargs["allow_redirects"] is False
    assert expected_header_key in (call_args.kwargs["headers"] or {})


@override_settings(VALIDATE_PROVIDER_KEYS_ON_SAVE=True)
def test_validate_provider_api_key_rejects_google_400_api_key_invalid():
    payload = {
        "error": {
            "code": 400,
            "message": "API key not valid. Please pass a valid API key.",
            "details": [{"reason": "API_KEY_INVALID"}],
        }
    }
    with patch(
        "model_hub.utils.provider_key_probe.requests.get",
        return_value=_fake_response(400, payload),
    ):
        with pytest.raises(ProviderKeyValidationError) as exc_info:
            validate_provider_api_key("gemini", "fake-gemini-key")

    assert str(exc_info.value) == KEY_REJECTED_MESSAGE


@override_settings(VALIDATE_PROVIDER_KEYS_ON_SAVE=True)
def test_validate_provider_api_key_rejects_403_and_network_errors():
    with patch(
        "model_hub.utils.provider_key_probe.requests.get",
        return_value=_fake_response(403),
    ):
        with pytest.raises(ProviderKeyValidationError) as exc_info:
            validate_provider_api_key("openai", "restricted-key")
    assert str(exc_info.value) == KEY_FORBIDDEN_MESSAGE

    with patch(
        "model_hub.utils.provider_key_probe.requests.get",
        side_effect=requests.exceptions.Timeout("timed out"),
    ):
        with pytest.raises(ProviderKeyValidationError) as exc_info:
            validate_provider_api_key("openai", "timeout-key")
    assert str(exc_info.value) == KEY_PROBE_UNREACHABLE_MESSAGE


def test_validate_provider_api_key_rejects_control_characters():
    with pytest.raises(ProviderKeyValidationError) as exc_info:
        validate_provider_api_key("openai", "sk-bad\r\nheader-injection")
    assert str(exc_info.value) == KEY_MALFORMED_MESSAGE


@override_settings(VALIDATE_PROVIDER_KEYS_ON_SAVE=True)
def test_validate_provider_api_key_accepts_200_and_deepgram_403():
    with patch(
        "model_hub.utils.provider_key_probe.requests.get",
        return_value=_fake_response(200, {"data": []}),
    ):
        validate_provider_api_key("openai", "valid-key-placeholder")

    with patch(
        "model_hub.utils.provider_key_probe.requests.get",
        return_value=_fake_response(403),
    ):
        validate_provider_api_key("deepgram", "valid-deepgram-placeholder")


@override_settings(VALIDATE_PROVIDER_KEYS_ON_SAVE=True)
def test_api_key_viewset_create_refuses_invalid_key_and_does_not_save():
    """OME-1798: POST /model-hub/api-keys/ must return 400 and never save a rejected key."""
    org = SimpleNamespace(id=uuid4(), pk=uuid4())
    ws = SimpleNamespace(id=uuid4(), pk=uuid4())
    user = SimpleNamespace(id=uuid4(), pk=uuid4(), organization=org)
    req = SimpleNamespace(
        data={"provider": "openai", "key": "qa-fake-openai-key-not-real"},
        user=user,
        organization=org,
        workspace=ws,
    )

    view = ApiKeyViewSet()
    view.request = req
    view.format_kwarg = None

    fake_serializer = MagicMock()
    fake_serializer.is_valid.return_value = True
    fake_serializer.validated_data = {
        "provider": "openai",
        "key": "qa-fake-openai-key-not-real",
        "config_json": None,
    }

    with (
        patch.object(view, "_key_scope", return_value={"organization": org, "workspace": ws}),
        patch.object(view, "get_serializer", return_value=fake_serializer),
        patch(
            "model_hub.utils.provider_key_probe.requests.get",
            return_value=_fake_response(401),
        ),
        patch("model_hub.views.run_prompt.ApiKey.no_workspace_objects.filter") as mock_filter,
    ):
        response = unwrap(ApiKeyViewSet.create)(view, req)

    assert response.status_code == 400
    assert KEY_REJECTED_MESSAGE in str(response.data)
    mock_filter.assert_not_called()


def test_classify_safe_provider_error_unwraps_chained_litellm_auth_error():
    """OME-1798: litellm_response & LLMHandler wrap litellm.AuthenticationError in
    plain Exception(concise_error) from e; classify_safe_provider_error must unwrap
    the chain and return the actionable key-rejected message, not 'Failed to run prompt'."""
    auth_err = litellm.AuthenticationError(
        message="Incorrect API key provided: sk-fake***",
        llm_provider="openai",
        model="gpt-4o-mini",
    )
    try:
        try:
            raise auth_err
        except Exception as inner:
            raise Exception("Incorrect API key provided") from inner
    except Exception as mid:
        try:
            raise Exception("Incorrect API key provided") from mid
        except Exception as outer:
            wrapped = outer

    msg = classify_safe_provider_error(wrapped)
    assert msg is not None
    assert "rejected the API key" in msg
    assert "sk-fake" not in msg
    assert get_run_prompt_error_message(wrapped) == msg


def test_classify_safe_provider_error_unwraps_anthropic_and_rate_limit_chains():
    anthropic_auth = litellm.AuthenticationError(
        message="authentication_error: invalid x-api-key",
        llm_provider="anthropic",
        model="claude-haiku-4-5",
    )
    try:
        raise Exception("invalid x-api-key") from anthropic_auth
    except Exception as wrapped_anth:
        msg_anth = classify_safe_provider_error(wrapped_anth)
    assert msg_anth is not None and "rejected the API key" in msg_anth

    rate_err = litellm.RateLimitError(
        message="rate limit exceeded",
        llm_provider="openai",
        model="gpt-4o-mini",
    )
    try:
        raise Exception("Rate limit exceeded") from rate_err
    except Exception as wrapped_rate:
        msg_rate = classify_safe_provider_error(wrapped_rate)
    assert msg_rate is not None and "rate limit or quota" in msg_rate


def test_classify_safe_provider_error_keeps_internal_exceptions_private():
    try:
        raise RuntimeError("postgres://user:supersecret@db:5432/tfc")
    except Exception as inner:
        try:
            raise Exception("unexpected failure") from inner
        except Exception as wrapped:
            assert classify_safe_provider_error(wrapped) is None
            fallback = get_run_prompt_error_message(wrapped)
            assert "supersecret" not in fallback
            assert "postgres://" not in fallback
