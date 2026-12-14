"""Saved credentials reach LiteLLM only with their own provider's credential.

A saved credential dict without a usable credential for its provider is
refused before any provider call, since LiteLLM would otherwise fill the gap
and the call uses the environment's credentials. A saved key is always sent
to its own provider: the provider is pinned on the call, and a model name
that points to another provider is refused. An OpenAI-compatible model id is
opaque, so an OpenAI key keeps any model id and is still sent to OpenAI.
"""

import re
import sys
import types
from types import SimpleNamespace
from unittest.mock import Mock

import litellm
import pytest

from agentic_eval.core_evals.run_prompt.litellm_models import (
    InvalidProviderKeyError,
    LiteLLMModelManager,
)
from agentic_eval.core_evals.run_prompt.runprompt_handlers import ModelHandlerContext
from agentic_eval.core_evals.run_prompt.runprompt_handlers.handlers import ImageHandler
from agentic_eval.core_evals.run_prompt.runprompt_handlers.utils import payload_builder
from model_hub.models.api_key import ApiKey
from model_hub.utils.custom_model_credentials import (
    API_KEY_REQUIRED,
    AWS_CREDENTIALS_REQUIRED,
    BEDROCK_API_KEY_REQUIRED,
    MODEL_PROVIDER_MISMATCH,
    CustomModelCredentialError,
    model_name_provider_mismatch,
)

BEDROCK_MODEL = "anthropic.claude-3-haiku-20240307-v1:0"
VERTEX_PREFIXED_MODEL = "vertex_ai/gemini-2.5-pro"
AWS_CONFIG = {
    "aws_access_key_id": "AKIAEXAMPLE",
    "aws_secret_access_key": "secret-example",
    "aws_region_name": "us-east-1",
}
REGION_ONLY = {"aws_region_name": "us-east-1"}
PROMPT = [{"role": "user", "content": "Score this."}]


def _matches(message):
    return re.escape(message)


def _completion_response():
    return SimpleNamespace(
        choices=[
            SimpleNamespace(message=SimpleNamespace(content="ok"), finish_reason="stop")
        ],
        usage=SimpleNamespace(total_tokens=2, prompt_tokens=1, completion_tokens=1),
    )


def _add_api_key(provider, api_key, model="local-model"):
    payload = {"model": model}
    payload_builder.PayloadBuilder._add_api_key(payload, provider, api_key)
    return payload


def _run_prompt(model="gpt-4o", output_format="string", content="Say hello"):
    from agentic_eval.core_evals.run_prompt.litellm_response import RunPrompt

    return RunPrompt(
        model=model,
        messages=[{"role": "user", "content": content}],
        organization_id="synthetic-org",
        output_format=output_format,
        temperature=None,
        frequency_penalty=None,
        presence_penalty=None,
        max_tokens=None,
        top_p=None,
        response_format=None,
        tool_choice=None,
        tools=None,
    )


def _image_handler(api_key, provider="openai", model="dall-e-3"):
    context = ModelHandlerContext(
        model=model,
        messages=[{"role": "user", "content": "Draw a lighthouse"}],
        organization_id="synthetic-org",
        api_key=api_key,
        provider=provider,
    )
    return ImageHandler(context)


def _evaluator(monkeypatch, provider, api_key, model_name):
    from agentic_eval.core.llm.llm import LLM

    monkeypatch.setattr(LLM, "_init_client", lambda *_: None)
    monkeypatch.setattr(LLM, "_requires_managed_transport", lambda *_: False)
    # No gateway client, so a call without a saved key goes to LiteLLM.
    gateway_module = types.ModuleType("ee.usage.services.gateway_llm_client")
    gateway_module.get_gateway_client = lambda: None
    monkeypatch.setitem(
        sys.modules, "ee.usage.services.gateway_llm_client", gateway_module
    )
    provider_call = Mock(return_value=_completion_response())
    monkeypatch.setattr("agentic_eval.core.llm.llm.litellm.completion", provider_call)
    llm = LLM(provider=provider, model_name=model_name, api_key=api_key)
    return llm, provider_call


def _saved_provider_key(organization, provider, config_json):
    return ApiKey.no_workspace_objects.create(
        organization=organization, provider=provider, config_json=config_json
    )


# ---------------------------------------------------------------------------
# A saved dict without its provider's credential is refused
# ---------------------------------------------------------------------------


def test_payload_builder_bedrock_region_only_is_refused():
    with pytest.raises(
        CustomModelCredentialError, match=_matches(AWS_CREDENTIALS_REQUIRED)
    ):
        _add_api_key("bedrock", dict(REGION_ONLY), model=BEDROCK_MODEL)


def test_run_prompt_bedrock_region_only_is_refused():
    prompt = _run_prompt(model=BEDROCK_MODEL)

    with pytest.raises(
        CustomModelCredentialError, match=_matches(AWS_CREDENTIALS_REQUIRED)
    ):
        prompt._create_payload("bedrock", dict(REGION_ONLY))


@pytest.mark.parametrize(
    "api_key",
    [{"api_base": "https://x.example"}, {"note": "x"}],
    ids=["api-base-only", "no-credential-field"],
)
def test_payload_builder_anthropic_dict_without_a_key_is_refused(api_key):
    with pytest.raises(CustomModelCredentialError, match=_matches(API_KEY_REQUIRED)):
        _add_api_key("anthropic", api_key)


@pytest.mark.parametrize(
    "api_key",
    [{"api_base": "https://x.example"}, {"note": "x"}],
    ids=["api-base-only", "no-credential-field"],
)
def test_run_prompt_anthropic_dict_without_a_key_is_refused(api_key):
    prompt = _run_prompt(model="local-model")

    with pytest.raises(CustomModelCredentialError, match=_matches(API_KEY_REQUIRED)):
        prompt._create_payload("anthropic", api_key)


def test_payload_builder_openai_dict_with_a_key_is_sent():
    payload = _add_api_key("openai", {"api_key": "k"}, model="gpt-4o")

    assert payload["api_key"] == "k"
    assert payload["model"] == "openai/gpt-4o"
    assert "custom_llm_provider" not in payload


@pytest.mark.django_db
def test_saved_bedrock_provider_key_with_region_only_is_refused(organization):
    _saved_provider_key(organization, "bedrock", dict(REGION_ONLY))
    manager = LiteLLMModelManager("synthetic-model", organization_id=organization.id)

    with pytest.raises(InvalidProviderKeyError) as raised:
        manager.get_provider_api_key(organization.id, "bedrock")

    assert raised.value.provider == "bedrock"
    assert BEDROCK_API_KEY_REQUIRED in str(raised.value)


@pytest.mark.django_db
def test_saved_bedrock_provider_key_with_aws_keys_is_returned(organization):
    _saved_provider_key(organization, "bedrock", dict(AWS_CONFIG))
    manager = LiteLLMModelManager("synthetic-model", organization_id=organization.id)

    assert manager.get_provider_api_key(organization.id, "bedrock") == AWS_CONFIG


# ---------------------------------------------------------------------------
# A saved string key is pinned to its own provider
# ---------------------------------------------------------------------------


def test_payload_builder_string_key_pins_its_provider():
    payload = _add_api_key("openai", "synthetic-key", model="gpt-4o")

    assert payload["custom_llm_provider"] == "openai"
    assert payload["api_key"] == "synthetic-key"
    assert payload["model"] == "gpt-4o"


def test_payload_builder_string_key_under_another_providers_model_is_refused():
    with pytest.raises(
        CustomModelCredentialError, match=_matches(MODEL_PROVIDER_MISMATCH)
    ):
        _add_api_key("anthropic", "synthetic-key", model=VERTEX_PREFIXED_MODEL)


def test_payload_builder_openai_string_key_keeps_a_vendor_prefixed_id():
    payload = _add_api_key("openai", "synthetic-key", model=VERTEX_PREFIXED_MODEL)

    assert payload["custom_llm_provider"] == "openai"
    assert payload["api_key"] == "synthetic-key"
    assert payload["model"] == VERTEX_PREFIXED_MODEL


@pytest.mark.parametrize(
    "model,provider,expected",
    [
        ("vertex_ai/x", "anthropic", True),
        ("vertex_ai/x", "openai", False),
        ("anthropic/x", "text-completion-openai", False),
        ("azure_ai/x", "azure", False),
        ("openai/x", "openai", False),
        ("meta-llama/x", "together_ai", False),
        ("gpt-4o", "openai", False),
        ("vertex_ai/x", "", False),
    ],
    ids=[
        "other-provider",
        "openai-id-is-opaque",
        "openai-family-id-is-opaque",
        "same-family",
        "same-provider",
        "not-a-provider-prefix",
        "no-prefix",
        "no-provider",
    ],
)
def test_model_name_provider_mismatch(model, provider, expected):
    assert model_name_provider_mismatch(model, provider) is expected


def test_image_run_with_a_string_key_pins_its_provider(monkeypatch):
    # Stop right after the provider call; only its arguments matter here.
    generate = Mock(side_effect=RuntimeError("provider called"))
    monkeypatch.setattr(litellm, "image_generation", generate)

    with pytest.raises(RuntimeError, match="provider called"):
        _image_handler("synthetic-key")._image_generation_response(start_time=0.0)

    kwargs = generate.call_args.kwargs
    assert kwargs["custom_llm_provider"] == "openai"
    assert kwargs["api_key"] == "synthetic-key"


def test_image_run_under_another_providers_model_is_refused(monkeypatch):
    generate = Mock()
    monkeypatch.setattr(litellm, "image_generation", generate)
    handler = _image_handler(
        "synthetic-key", provider="anthropic", model="vertex_ai/imagen"
    )

    with pytest.raises(
        CustomModelCredentialError, match=_matches(MODEL_PROVIDER_MISMATCH)
    ):
        handler._image_generation_response(start_time=0.0)

    generate.assert_not_called()


def test_image_run_with_an_openai_key_keeps_a_vendor_prefixed_id(monkeypatch):
    # Stop right after the provider call; only its arguments matter here.
    generate = Mock(side_effect=RuntimeError("provider called"))
    monkeypatch.setattr(litellm, "image_generation", generate)
    handler = _image_handler("synthetic-key", model="vertex_ai/imagen")

    with pytest.raises(RuntimeError, match="provider called"):
        handler._image_generation_response(start_time=0.0)

    kwargs = generate.call_args.kwargs
    assert kwargs["custom_llm_provider"] == "openai"
    assert kwargs["model"] == "vertex_ai/imagen"
    assert kwargs["api_key"] == "synthetic-key"


def test_run_prompt_image_with_a_string_key_pins_its_provider(monkeypatch):
    generate = Mock(side_effect=RuntimeError("provider called"))
    monkeypatch.setattr(litellm, "image_generation", generate)
    prompt = _run_prompt(
        model="dall-e-3", output_format="image", content="Draw a lighthouse"
    )

    with pytest.raises(RuntimeError, match="provider called"):
        prompt._image_generation_response(0.0, "synthetic-key", "openai")

    kwargs = generate.call_args.kwargs
    assert kwargs["custom_llm_provider"] == "openai"
    assert kwargs["api_key"] == "synthetic-key"


def test_run_prompt_image_under_another_providers_model_is_refused(monkeypatch):
    generate = Mock()
    monkeypatch.setattr(litellm, "image_generation", generate)
    prompt = _run_prompt(
        model="vertex_ai/imagen", output_format="image", content="Draw a lighthouse"
    )

    with pytest.raises(
        CustomModelCredentialError, match=_matches(MODEL_PROVIDER_MISMATCH)
    ):
        prompt._image_generation_response(0.0, "synthetic-key", "anthropic")

    generate.assert_not_called()


# ---------------------------------------------------------------------------
# Evaluator calls with a string key
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_evaluator_string_key_under_another_providers_model_is_refused(monkeypatch):
    llm, provider_call = _evaluator(
        monkeypatch, "anthropic", "synthetic-key", VERTEX_PREFIXED_MODEL
    )

    # The call is pinned to the key's own provider, so a model name for
    # another provider is refused.
    with pytest.raises(ValueError, match=_matches(MODEL_PROVIDER_MISMATCH)):
        llm.call_llm(PROMPT, "anthropic")

    provider_call.assert_not_called()


@pytest.mark.django_db
def test_evaluator_openai_string_key_sends_a_vendor_prefixed_id_to_openai(
    monkeypatch,
):
    llm, provider_call = _evaluator(
        monkeypatch, "openai", "synthetic-key", VERTEX_PREFIXED_MODEL
    )

    assert llm.call_llm(PROMPT, "openai") == "ok"

    kwargs = provider_call.call_args.kwargs
    assert kwargs["model"] == f"openai/{VERTEX_PREFIXED_MODEL}"
    assert kwargs["api_key"] == "synthetic-key"
    assert "custom_llm_provider" not in kwargs


@pytest.mark.django_db
def test_evaluator_call_without_a_saved_key_keeps_the_model_name(monkeypatch):
    llm, provider_call = _evaluator(monkeypatch, "openai", None, VERTEX_PREFIXED_MODEL)

    assert llm.call_llm(PROMPT, "openai") == "ok"

    provider_call.assert_called_once()
    assert provider_call.call_args.kwargs["model"] == VERTEX_PREFIXED_MODEL
