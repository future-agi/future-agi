"""Optimizer credentials are mapped into string litellm kwargs.

A saved JSON or custom model credential is a dict. Handed to litellm as
``api_key`` it fails inside the OpenAI client ("'dict' object has no
attribute 'encode'"), so it is mapped by its own provider first, and refused
before any model call when it can't be sent. Every saved credential, a plain
key included, is pinned to the provider it was saved for, and a model name
for another provider is refused.
"""

import re
import socket

import pytest

from model_hub.utils.custom_model_credentials import (
    API_KEY_REQUIRED,
    CUSTOM_ENDPOINT_NOT_SUPPORTED,
    MODEL_PROVIDER_MISMATCH,
    PROVIDER_UNKNOWN,
    CustomModelCredentialError,
)
from simulate.utils.llm import (
    REFLECTION_MODEL_OVERRIDE_NOT_SUPPORTED,
    TEACHER_MODEL_OVERRIDE_NOT_SUPPORTED,
    check_optimizer_credentials,
    litellm_credential_kwargs,
    optimizer_call_model,
    reflection_model_for,
    teacher_model_for,
)

SYNTHETIC_KEY = "sk-synthetic-not-a-real-key"
SYNTHETIC_BASE = "https://llm.example.test/v1"
SYNTHETIC_JSON = {"api_key": SYNTHETIC_KEY, "api_base": SYNTHETIC_BASE}
ALL_OPTIMIZERS = (
    "random_search",
    "bayesian",
    "metaprompt",
    "protegi",
    "promptwizard",
    "gepa",
    # A type added later is checked too, not skipped.
    "synthetic_new_optimizer",
)


@pytest.fixture(autouse=True)
def _stub_synthetic_endpoint_dns(monkeypatch):
    real_getaddrinfo = socket.getaddrinfo

    def fake_getaddrinfo(host, port, *args, **kwargs):
        if host == "llm.example.test":
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0))]
        return real_getaddrinfo(host, port, *args, **kwargs)

    monkeypatch.setattr("tfc.utils.ssrf_guard.socket.getaddrinfo", fake_getaddrinfo)


def _no_dict_values(kwargs):
    return not any(isinstance(value, dict) for value in kwargs.values())


def test_string_key_is_pinned_to_its_provider():
    assert litellm_credential_kwargs("gpt-4o", SYNTHETIC_KEY, "openai") == {
        "model": "gpt-4o",
        "custom_llm_provider": "openai",
        "api_key": SYNTHETIC_KEY,
    }


def test_openai_key_stays_on_openai_for_any_model_name():
    kwargs = litellm_credential_kwargs(
        "anthropic/claude-sonnet-4", SYNTHETIC_KEY, "openai"
    )

    assert kwargs["custom_llm_provider"] == "openai"
    assert kwargs["api_key"] == SYNTHETIC_KEY


@pytest.mark.parametrize(
    "credential",
    [SYNTHETIC_KEY, SYNTHETIC_JSON],
    ids=["string-key", "json-credential"],
)
def test_model_for_another_provider_is_refused(credential):
    with pytest.raises(
        CustomModelCredentialError, match=re.escape(MODEL_PROVIDER_MISMATCH)
    ):
        litellm_credential_kwargs("vertex_ai/gemini-2.5-pro", credential, "anthropic")


def test_string_key_without_provider_is_refused():
    with pytest.raises(CustomModelCredentialError, match=re.escape(PROVIDER_UNKNOWN)):
        litellm_credential_kwargs("gpt-4o", SYNTHETIC_KEY, None)


@pytest.mark.parametrize("blank", [None, "", "   "], ids=["none", "empty", "spaces"])
def test_blank_key_is_refused(blank):
    with pytest.raises(CustomModelCredentialError, match=re.escape(API_KEY_REQUIRED)):
        litellm_credential_kwargs("gpt-4o", blank, "openai")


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


def test_teacher_model_defaults_to_optimizer_model():
    assert teacher_model_for(None, "gpt-4o") == "gpt-4o"
    assert teacher_model_for({}, "gpt-4o") == "gpt-4o"
    assert teacher_model_for({"teacher_model": "gpt-4o-mini"}, "gpt-4o") == (
        "gpt-4o-mini"
    )


def test_optimizer_call_model_per_optimizer():
    config = {"reflection_model": "reflect-model", "teacher_model": "teach-model"}

    assert optimizer_call_model("gepa", "opt-model", config) == "reflect-model"
    assert optimizer_call_model("random_search", "opt-model", config) == "teach-model"
    assert optimizer_call_model("bayesian", "opt-model", config) == "teach-model"
    for optimizer in ("metaprompt", "protegi", "promptwizard", None):
        assert optimizer_call_model(optimizer, "opt-model", config) == "opt-model"


@pytest.mark.parametrize("optimizer_type", ALL_OPTIMIZERS)
def test_check_covers_every_optimizer(optimizer_type):
    with pytest.raises(ValueError, match=re.escape(PROVIDER_UNKNOWN)):
        check_optimizer_credentials(optimizer_type, "gpt-4o", {}, SYNTHETIC_JSON, None)
    with pytest.raises(ValueError, match=re.escape(PROVIDER_UNKNOWN)):
        check_optimizer_credentials(optimizer_type, "gpt-4o", {}, SYNTHETIC_KEY, None)


@pytest.mark.parametrize("optimizer_type", ALL_OPTIMIZERS)
def test_check_refuses_another_providers_model(optimizer_type):
    with pytest.raises(ValueError, match=re.escape(MODEL_PROVIDER_MISMATCH)):
        check_optimizer_credentials(
            optimizer_type, "vertex_ai/gemini-2.5-pro", {}, SYNTHETIC_KEY, "anthropic"
        )


@pytest.mark.parametrize("optimizer_type", ALL_OPTIMIZERS)
def test_check_allows_credentials_for_their_own_provider(optimizer_type):
    check_optimizer_credentials(optimizer_type, "gpt-4o", {}, SYNTHETIC_KEY, "openai")
    check_optimizer_credentials(
        optimizer_type, "my-hosted-model", {}, SYNTHETIC_JSON, "openai"
    )


@pytest.mark.parametrize("optimizer_type", ["random_search", "bayesian"])
def test_check_refuses_teacher_override_for_dict_credential(optimizer_type):
    with pytest.raises(
        ValueError, match=re.escape(TEACHER_MODEL_OVERRIDE_NOT_SUPPORTED)
    ):
        check_optimizer_credentials(
            optimizer_type,
            "my-hosted-model",
            {"teacher_model": "gpt-4o"},
            SYNTHETIC_JSON,
            "openai",
        )


@pytest.mark.parametrize("optimizer_type", ["random_search", "bayesian"])
def test_check_refuses_teacher_model_for_another_provider(optimizer_type):
    with pytest.raises(ValueError, match=re.escape(MODEL_PROVIDER_MISMATCH)):
        check_optimizer_credentials(
            optimizer_type,
            "claude-sonnet-4",
            {"teacher_model": "vertex_ai/gemini-2.5-pro"},
            SYNTHETIC_KEY,
            "anthropic",
        )


@pytest.mark.parametrize("optimizer_type", ["random_search", "bayesian"])
def test_check_allows_teacher_override_for_string_key(optimizer_type):
    check_optimizer_credentials(
        optimizer_type,
        "gpt-4o",
        {"teacher_model": "gpt-4o-mini"},
        SYNTHETIC_KEY,
        "openai",
    )


@pytest.mark.parametrize("optimizer_type", ["metaprompt", "protegi", "promptwizard"])
def test_teacher_model_setting_is_not_used_by_other_optimizers(optimizer_type):
    # These optimizers always call the optimizer model itself.
    check_optimizer_credentials(
        optimizer_type,
        "my-hosted-model",
        {"teacher_model": "gpt-4o"},
        SYNTHETIC_JSON,
        "openai",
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
