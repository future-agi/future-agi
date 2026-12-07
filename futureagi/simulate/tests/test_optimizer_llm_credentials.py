"""Optimizer credentials are mapped into string litellm kwargs.

A saved JSON or custom model credential is a dict. Handed to litellm as
``api_key`` it fails inside the OpenAI client ("'dict' object has no
attribute 'encode'"), so it is mapped by its own provider first, and refused
before any model call when it can't be sent.
"""

import re

import pytest

from model_hub.utils.custom_model_credentials import (
    CUSTOM_ENDPOINT_NOT_SUPPORTED,
    PROVIDER_UNKNOWN,
    CustomModelCredentialError,
)
from simulate.utils.llm import (
    REFLECTION_MODEL_OVERRIDE_NOT_SUPPORTED,
    check_optimizer_credentials,
    litellm_credential_kwargs,
    reflection_model_for,
)

SYNTHETIC_KEY = "sk-synthetic-not-a-real-key"
SYNTHETIC_BASE = "https://llm.example.test/v1"


def _no_dict_values(kwargs):
    return not any(isinstance(value, dict) for value in kwargs.values())


def test_string_key_is_passed_unchanged():
    assert litellm_credential_kwargs("gpt-4o", SYNTHETIC_KEY, "openai") == {
        "model": "gpt-4o",
        "api_key": SYNTHETIC_KEY,
    }
    # The provider is not needed for a plain string key.
    assert litellm_credential_kwargs("gpt-4o", SYNTHETIC_KEY, None) == {
        "model": "gpt-4o",
        "api_key": SYNTHETIC_KEY,
    }


def test_json_dict_key_becomes_string_kwargs():
    kwargs = litellm_credential_kwargs(
        "gpt-4o", {"api_key": SYNTHETIC_KEY, "api_base": SYNTHETIC_BASE}, "openai"
    )

    assert kwargs["api_key"] == SYNTHETIC_KEY
    assert isinstance(kwargs["api_key"], str)
    assert kwargs["api_base"] == SYNTHETIC_BASE
    assert kwargs["model"] == "openai/gpt-4o"
    assert _no_dict_values(kwargs)


def test_openai_prefixed_model_is_not_prefixed_twice():
    kwargs = litellm_credential_kwargs(
        "openai/gpt-4o",
        {"api_key": SYNTHETIC_KEY, "api_base": SYNTHETIC_BASE},
        "openai",
    )

    assert kwargs["model"] == "openai/gpt-4o"


def test_saved_lone_key_keeps_its_provider():
    kwargs = litellm_credential_kwargs("gpt-4o", {"key": SYNTHETIC_KEY}, "openai")

    assert kwargs["api_key"] == SYNTHETIC_KEY
    assert kwargs["custom_llm_provider"] == "openai"
    assert _no_dict_values(kwargs)


def test_custom_endpoint_dict_with_openai_provider_is_mapped():
    """An OpenAI-compatible custom model: key and endpoint, opaque model id."""
    kwargs = litellm_credential_kwargs(
        "my-hosted-model",
        {"api_key": SYNTHETIC_KEY, "api_base": SYNTHETIC_BASE},
        "openai",
    )

    assert kwargs == {
        "model": "openai/my-hosted-model",
        "api_key": SYNTHETIC_KEY,
        "api_base": SYNTHETIC_BASE,
    }


def test_custom_http_endpoint_dict_is_refused():
    with pytest.raises(
        CustomModelCredentialError, match=re.escape(CUSTOM_ENDPOINT_NOT_SUPPORTED)
    ):
        litellm_credential_kwargs(
            "my-hosted-model",
            {"api_key": SYNTHETIC_KEY, "api_base": SYNTHETIC_BASE},
            "custom",
        )


def test_dict_key_without_provider_is_refused():
    with pytest.raises(CustomModelCredentialError, match=re.escape(PROVIDER_UNKNOWN)):
        litellm_credential_kwargs(
            "gpt-4o", {"api_key": SYNTHETIC_KEY, "api_base": SYNTHETIC_BASE}, None
        )


def test_reflection_model_defaults_to_optimizer_model():
    assert reflection_model_for(None, "gpt-4o") == "gpt-4o"
    assert reflection_model_for({}, "gpt-4o") == "gpt-4o"
    assert reflection_model_for({"reflection_model": "gpt-4o-mini"}, "gpt-4o") == (
        "gpt-4o-mini"
    )


def test_check_ignores_other_optimizers():
    # Only GEPA's reflection LM uses this mapping today.
    check_optimizer_credentials(
        "random_search", "gpt-4o", {}, {"api_key": SYNTHETIC_KEY}, None
    )


def test_check_refuses_gepa_dict_without_provider():
    with pytest.raises(ValueError, match=re.escape(PROVIDER_UNKNOWN)):
        check_optimizer_credentials(
            "gepa", "gpt-4o", {}, {"api_key": SYNTHETIC_KEY}, None
        )


def test_check_refuses_reflection_override_for_dict_credential():
    with pytest.raises(
        ValueError, match=re.escape(REFLECTION_MODEL_OVERRIDE_NOT_SUPPORTED)
    ):
        check_optimizer_credentials(
            "gepa",
            "gpt-4o",
            {"reflection_model": "gemini/gemini-2.5-flash"},
            {"api_key": SYNTHETIC_KEY, "api_base": SYNTHETIC_BASE},
            "openai",
        )


def test_check_allows_reflection_override_for_string_key():
    check_optimizer_credentials(
        "gepa",
        "gpt-4o",
        {"reflection_model": "gpt-4o-mini"},
        SYNTHETIC_KEY,
        "openai",
    )
