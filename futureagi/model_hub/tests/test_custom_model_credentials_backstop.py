"""Custom models send LiteLLM only the credential fields they saved.

Every builder copies an allowlist of credential fields out of a saved config
and runs one last check on the payload, keyed on the provider LiteLLM will
use. These tests pin each rule of that check and of the copy helpers:

* Vertex AI runs only on a full service account key, never on an API key,
  base URL or string key, whatever the provider spelling.
* Routing overrides and settings that pick the environment's identity (AWS
  profile, web identity, STS or runtime endpoint, a role) are refused when
  saved and dropped, by name only in the log, at run time.
* Custom endpoint models never go through LiteLLM.
* Image, speech and transcription calls carry a string API key of their own.
"""

import json
import re
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

import litellm
import pytest
from google.auth.exceptions import RefreshError, TransportError

from agentic_eval.core_evals.run_prompt.litellm_models import LiteLLMModelManager
from agentic_eval.core_evals.run_prompt.runprompt_handlers import ModelHandlerContext
from agentic_eval.core_evals.run_prompt.runprompt_handlers.handlers import (
    ImageHandler,
    LLMHandler,
)
from agentic_eval.core_evals.run_prompt.runprompt_handlers.handlers.tts.speech_api_handler import (
    SpeechAPIHandler,
)
from agentic_eval.core_evals.run_prompt.runprompt_handlers.utils import payload_builder
from model_hub.models.api_key import ApiKey
from model_hub.models.custom_models import CustomAIModel
from model_hub.utils.custom_model_credentials import (
    API_KEY_REQUIRED,
    CUSTOM_ENDPOINT_NOT_SUPPORTED,
    DISALLOWED_CREDENTIAL_FIELDS,
    VERTEX_AUDIO_NOT_SUPPORTED,
    VERTEX_CREDENTIALS_REQUIRED,
    VERTEX_LOCATION_INVALID,
    VERTEX_SIGN_IN_FAILED,
    CustomModelCredentialError,
    audio_api_key,
    check_litellm_payload_credentials,
    custom_model_credential_error,
    service_account_info,
    vertex_location,
    vertex_sign_in_failed,
)
from model_hub.utils.utils import validate_model_working

CREATE_URL = "/model-hub/custom_models/create/"
EDIT_URL = "/model-hub/custom_models/edit/"
API_KEYS_URL = "/model-hub/api-keys/"
API_BASE = "https://llm.example.test/v1"
USER_KEY = "synthetic-user-key"
BEDROCK_MODEL = "anthropic.claude-3-haiku-20240307-v1:0"
VERTEX_MODEL = "gemini-2.5-pro"
AWS_CONFIG = {
    "aws_access_key_id": "AKIAEXAMPLE",
    "aws_secret_access_key": "secret-example",
    "aws_region_name": "us-east-1",
}
# A synthetic Vertex AI service account key; the private key is a plain
# placeholder string. Every field here is one the copy helper keeps.
SERVICE_ACCOUNT = {
    "type": "service_account",
    "project_id": "synthetic-project",
    "private_key_id": "synthetic-private-key-id",
    "private_key": "synthetic-private-key",
    "client_email": "synthetic@synthetic-project.iam.gserviceaccount.com",
    "client_id": "000000000000000000000",
    "auth_uri": "https://accounts.google.com/o/oauth2/auth",
    "token_uri": "https://oauth2.googleapis.com/token",
    "universe_domain": "googleapis.com",
}
NOT_A_SERVICE_ACCOUNT = {"project_id": "synthetic-project", "location": "us-central1"}
# Settings a Bedrock row may carry next to valid keys that must never reach
# LiteLLM: a provider override, an endpoint, a routing id and a profile.
BEDROCK_OVERRIDES = {
    "custom_llm_provider": "openai",
    "api_base": API_BASE,
    "deployment_id": "synthetic-deployment",
    "aws_profile_name": "synthetic-profile",
}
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


@pytest.fixture
def completion(monkeypatch):
    mock = Mock(return_value=_completion_response())
    monkeypatch.setattr("model_hub.utils.utils.litellm.completion", mock)
    return mock


@pytest.fixture
def sdk_available(monkeypatch):
    # Keeps the optional Vertex SDK check out of the way of credential checks.
    monkeypatch.setattr(
        "model_hub.views.custom_model.vertex_ai_sdk_available", lambda: True
    )


@pytest.fixture
def credential_log(monkeypatch):
    log = Mock()
    monkeypatch.setattr("model_hub.utils.custom_model_credentials.logger", log)
    return log


def _create_body(provider, config_json, model_name="local-llama", key=None):
    body = {
        "model_provider": provider,
        "model_name": model_name,
        "input_token_cost": 0,
        "output_token_cost": 0,
        "config_json": config_json,
    }
    if key is not None:
        body["key"] = key
    return body


def _saved_model(organization, workspace, user, provider, key_config, name):
    return CustomAIModel.objects.create(
        user_model_id=name,
        provider=provider,
        input_token_cost=0,
        output_token_cost=0,
        organization=organization,
        workspace=workspace,
        user=user,
        key_config=key_config,
    )


def _add_api_key(provider, api_key, model="local-model"):
    payload = {"model": model}
    payload_builder.PayloadBuilder._add_api_key(payload, provider, api_key)
    return payload


def _evaluator(monkeypatch, provider, api_key):
    from agentic_eval.core.llm.llm import LLM

    monkeypatch.setattr(LLM, "_init_client", lambda *_: None)
    provider_call = Mock(return_value=_completion_response())
    monkeypatch.setattr("agentic_eval.core.llm.llm.litellm.completion", provider_call)
    llm = LLM(provider=provider, model_name="local-model", api_key=api_key)
    return llm, provider_call


def _image_handler(api_key, provider="openai"):
    context = ModelHandlerContext(
        model="dall-e-3",
        messages=[{"role": "user", "content": "Draw a lighthouse"}],
        organization_id="synthetic-org",
        api_key=api_key,
        provider=provider,
    )
    return ImageHandler(context)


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


# ---------------------------------------------------------------------------
# Vertex AI: an API key member is never a Vertex credential
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "config",
    [
        {"config_json": {"key": USER_KEY}},
        {"config_json": {**SERVICE_ACCOUNT, "key": USER_KEY}},
        {"config_json": {**SERVICE_ACCOUNT, "api_key": USER_KEY}},
        {"config_json": {**SERVICE_ACCOUNT, "api_base": API_BASE}},
        {**SERVICE_ACCOUNT, "key": USER_KEY},
        {**SERVICE_ACCOUNT, "api_key": USER_KEY},
    ],
    ids=[
        "wrapped-key-only",
        "wrapped-service-account-and-key",
        "wrapped-service-account-and-api-key",
        "wrapped-service-account-and-api-base",
        "flat-service-account-and-key",
        "flat-service-account-and-api-key",
    ],
)
def test_vertex_config_with_an_api_key_member_is_refused(config):
    assert custom_model_credential_error("vertex_ai", config) == (
        VERTEX_CREDENTIALS_REQUIRED
    )


@pytest.mark.django_db
@pytest.mark.parametrize(
    "config_json,key",
    [
        ({**SERVICE_ACCOUNT, "key": USER_KEY}, None),
        ({"key": USER_KEY}, None),
        (dict(SERVICE_ACCOUNT), USER_KEY),
    ],
    ids=["service-account-and-key", "key-only", "top-level-key"],
)
def test_create_vertex_with_an_api_key_is_refused(
    auth_client, organization, completion, sdk_available, config_json, key
):
    response = auth_client.post(
        CREATE_URL,
        _create_body("vertex_ai", config_json, VERTEX_MODEL, key),
        format="json",
    )

    assert response.status_code == 400, response.data
    assert VERTEX_CREDENTIALS_REQUIRED in str(response.data)
    completion.assert_not_called()
    assert not CustomAIModel.no_workspace_objects.filter(
        organization=organization, provider="vertex_ai"
    ).exists()


@pytest.mark.django_db
def test_create_vertex_with_service_account_sends_only_its_fields(
    auth_client, organization, completion, sdk_available
):
    config_json = {
        **SERVICE_ACCOUNT,
        "location": "us-central1",
        "display_name": "synthetic",
    }

    response = auth_client.post(
        CREATE_URL, _create_body("vertex_ai", config_json, VERTEX_MODEL), format="json"
    )

    assert response.status_code == 200, response.data
    completion.assert_called_once()
    kwargs = completion.call_args.kwargs
    assert kwargs["custom_llm_provider"] == "vertex_ai"
    assert json.loads(kwargs["vertex_credentials"]) == SERVICE_ACCOUNT
    assert kwargs["vertex_location"] == "us-central1"
    assert "api_key" not in kwargs
    assert "api_base" not in kwargs
    assert CustomAIModel.no_workspace_objects.filter(
        organization=organization, user_model_id=f"vertex_ai/{VERTEX_MODEL}"
    ).exists()


# ---------------------------------------------------------------------------
# A string key or OpenAI-shaped dict for a catalog Vertex AI provider
# ---------------------------------------------------------------------------


def test_string_key_for_a_vertex_provider_is_refused():
    with pytest.raises(
        CustomModelCredentialError, match=_matches(VERTEX_CREDENTIALS_REQUIRED)
    ):
        _add_api_key("vertex_ai", "synthetic-key", model=VERTEX_MODEL)


def test_openai_shaped_dict_for_a_vertex_provider_is_refused():
    with pytest.raises(
        CustomModelCredentialError, match=_matches(VERTEX_CREDENTIALS_REQUIRED)
    ):
        _add_api_key(
            "vertex_ai", {"api_key": "k", "api_base": "https://x"}, model=VERTEX_MODEL
        )


def test_vertex_service_account_row_builds_vertex_credentials():
    payload = _add_api_key(
        "vertex_ai",
        {"config_json": {**SERVICE_ACCOUNT, "location": "us-central1"}},
        model=VERTEX_MODEL,
    )

    assert payload["custom_llm_provider"] == "vertex_ai"
    assert json.loads(payload["vertex_credentials"]) == SERVICE_ACCOUNT
    assert payload["vertex_location"] == "us-central1"
    assert "api_key" not in payload


# ---------------------------------------------------------------------------
# Provider spelling
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_create_with_mixed_case_vertex_provider_checks_vertex_credentials(
    auth_client, organization, sdk_available, monkeypatch
):
    validate = Mock(return_value="ok")
    monkeypatch.setattr("model_hub.views.custom_model.validate_model_working", validate)
    endpoint = Mock()
    monkeypatch.setattr("model_hub.utils.utils.post_custom_endpoint", endpoint)
    # An endpoint is present, so falling through to the custom-endpoint
    # branch would have posted to it.
    config_json = {**NOT_A_SERVICE_ACCOUNT, "api_base": API_BASE}

    response = auth_client.post(
        CREATE_URL, _create_body("Vertex_AI", config_json, VERTEX_MODEL), format="json"
    )

    assert response.status_code == 400, response.data
    assert VERTEX_CREDENTIALS_REQUIRED in str(response.data)
    validate.assert_not_called()
    endpoint.assert_not_called()
    assert not CustomAIModel.no_workspace_objects.filter(
        organization=organization, user_model_id__endswith=VERTEX_MODEL
    ).exists()


def test_validation_with_mixed_case_vertex_provider_never_posts_to_an_endpoint(
    completion, monkeypatch
):
    endpoint = Mock()
    monkeypatch.setattr("model_hub.utils.utils.post_custom_endpoint", endpoint)

    result = validate_model_working(
        f"vertex_ai/{VERTEX_MODEL}",
        {"config_json": {**NOT_A_SERVICE_ACCOUNT, "api_base": API_BASE}},
        "Vertex_AI",
    )

    assert isinstance(result, Exception)
    assert str(result) == VERTEX_CREDENTIALS_REQUIRED
    endpoint.assert_not_called()
    completion.assert_not_called()


def test_validation_with_mixed_case_vertex_provider_uses_the_vertex_branch(
    completion, monkeypatch
):
    endpoint = Mock()
    monkeypatch.setattr("model_hub.utils.utils.post_custom_endpoint", endpoint)

    result = validate_model_working(
        f"vertex_ai/{VERTEX_MODEL}", {"config_json": dict(SERVICE_ACCOUNT)}, "Vertex_AI"
    )

    assert result == "ok"
    endpoint.assert_not_called()
    kwargs = completion.call_args.kwargs
    assert kwargs["custom_llm_provider"] == "vertex_ai"
    assert json.loads(kwargs["vertex_credentials"]) == SERVICE_ACCOUNT


# ---------------------------------------------------------------------------
# Saved settings never override the builder's own routing
# ---------------------------------------------------------------------------


def test_payload_builder_bedrock_row_drops_routing_and_profile_settings(
    credential_log,
):
    payload = _add_api_key(
        "bedrock", {**AWS_CONFIG, **BEDROCK_OVERRIDES}, model=BEDROCK_MODEL
    )

    assert payload["custom_llm_provider"] == "bedrock"
    assert payload["model"] == BEDROCK_MODEL
    assert {name: payload.get(name) for name in AWS_CONFIG} == AWS_CONFIG
    for name in ("api_base", "deployment_id", "aws_profile_name"):
        assert name not in payload
    credential_log.warning.assert_called_once_with(
        "credential_fields_dropped",
        provider="bedrock",
        site="payload_builder",
        fields=["aws_profile_name", "custom_llm_provider", "deployment_id"],
    )


@pytest.mark.django_db
def test_evaluator_bedrock_row_drops_routing_and_profile_settings(monkeypatch):
    llm, provider_call = _evaluator(
        monkeypatch, "bedrock", {**AWS_CONFIG, **BEDROCK_OVERRIDES}
    )

    assert llm.call_llm(PROMPT, "bedrock") == "ok"

    kwargs = provider_call.call_args.kwargs
    assert kwargs["custom_llm_provider"] == "bedrock"
    assert {name: kwargs.get(name) for name in AWS_CONFIG} == AWS_CONFIG
    for name in ("api_base", "deployment_id", "aws_profile_name"):
        assert name not in kwargs


def test_run_prompt_bedrock_row_drops_routing_and_profile_settings():
    payload = _run_prompt(model=BEDROCK_MODEL)._create_payload(
        "bedrock", {**AWS_CONFIG, **BEDROCK_OVERRIDES}
    )

    assert payload["custom_llm_provider"] == "bedrock"
    assert {name: payload.get(name) for name in AWS_CONFIG} == AWS_CONFIG
    for name in ("api_base", "deployment_id", "aws_profile_name"):
        assert name not in payload


@pytest.mark.parametrize(
    "extra",
    [
        {"base_url": API_BASE},
        {"fallbacks": ["gpt-4o"]},
        {"model_list": [{"model_name": "synthetic"}]},
        {"deployment_id": "synthetic-deployment"},
        {"azure": True},
        {"aws_profile_name": "synthetic-profile"},
        {"aws_web_identity_token": "synthetic-token"},
        {"aws_sts_endpoint": "https://sts.example.test"},
        {"aws_bedrock_runtime_endpoint": "https://runtime.example.test"},
        {"aws_role_name": "synthetic-role"},
        {"aws_role_name": "synthetic-role", "aws_region_name": "us-east-1"},
    ],
)
def test_payload_with_routing_or_ambient_settings_is_refused(extra):
    with pytest.raises(
        CustomModelCredentialError, match=_matches(DISALLOWED_CREDENTIAL_FIELDS)
    ):
        check_litellm_payload_credentials(
            {"model": BEDROCK_MODEL, "api_key": USER_KEY, **extra}, "bedrock"
        )


def test_payload_with_a_role_next_to_access_keys_is_refused():
    with pytest.raises(
        CustomModelCredentialError, match=_matches(DISALLOWED_CREDENTIAL_FIELDS)
    ):
        check_litellm_payload_credentials(
            {"model": BEDROCK_MODEL, **AWS_CONFIG, "aws_role_name": "synthetic-role"},
            "bedrock",
        )


def test_aws_role_is_never_copied():
    with_keys = _add_api_key(
        "bedrock", {**AWS_CONFIG, "aws_role_name": "synthetic-role"}
    )
    without_keys = _add_api_key(
        "bedrock",
        {
            "api_key": USER_KEY,
            "aws_region_name": "us-east-1",
            "aws_role_name": "synthetic-role",
        },
    )

    assert "aws_role_name" not in with_keys
    assert {name: with_keys.get(name) for name in AWS_CONFIG} == AWS_CONFIG
    assert "aws_role_name" not in without_keys
    assert without_keys["api_key"] == USER_KEY


# ---------------------------------------------------------------------------
# A {"key", "custom_provider"} OpenAI row
# ---------------------------------------------------------------------------


def test_payload_builder_openai_key_row_sends_api_key_only():
    payload = _add_api_key(
        "openai", {"key": USER_KEY, "custom_provider": True}, model="gpt-4o"
    )

    assert payload["api_key"] == USER_KEY
    assert payload["model"] == "openai/gpt-4o"
    assert "key" not in payload
    assert "custom_provider" not in payload
    assert "custom_llm_provider" not in payload


def test_run_prompt_openai_key_row_sends_api_key_only():
    payload = _run_prompt()._create_payload(
        "openai", {"key": USER_KEY, "custom_provider": True}
    )

    assert payload["api_key"] == USER_KEY
    assert payload["model"] == "openai/gpt-4o"
    assert "key" not in payload
    assert "custom_provider" not in payload


# ---------------------------------------------------------------------------
# SageMaker rows sign with their own AWS keys
# ---------------------------------------------------------------------------


def test_sagemaker_row_puts_aws_credentials_at_top_level():
    config = {**AWS_CONFIG, "aws_session_token": "synthetic-session-token"}

    payload = _add_api_key("sagemaker", dict(config), model="synthetic-endpoint")

    assert payload["custom_llm_provider"] == "sagemaker"
    assert {name: payload.get(name) for name in config} == config
    assert "api_key" not in payload


def test_run_prompt_sagemaker_row_puts_aws_credentials_at_top_level():
    payload = _run_prompt(model="synthetic-endpoint")._create_payload(
        "sagemaker", dict(AWS_CONFIG)
    )

    assert payload["custom_llm_provider"] == "sagemaker"
    assert {name: payload.get(name) for name in AWS_CONFIG} == AWS_CONFIG
    assert "api_key" not in payload


# ---------------------------------------------------------------------------
# Custom endpoint models never go through LiteLLM
# ---------------------------------------------------------------------------


def test_payload_check_refuses_custom_unless_it_goes_to_http():
    with pytest.raises(
        CustomModelCredentialError, match=_matches(CUSTOM_ENDPOINT_NOT_SUPPORTED)
    ):
        check_litellm_payload_credentials({"model": "local-model"}, "custom")

    assert (
        check_litellm_payload_credentials(
            {"model": "local-model"}, "custom", custom_goes_to_http=True
        )
        is None
    )

    for goes_to_http in (True, False):
        with pytest.raises(
            CustomModelCredentialError, match=_matches(CUSTOM_ENDPOINT_NOT_SUPPORTED)
        ):
            check_litellm_payload_credentials(
                {"model": "local-model"},
                "custom_synthetic",
                custom_goes_to_http=goes_to_http,
            )


def test_payload_check_uses_the_payload_provider_first():
    # LiteLLM routes on custom_llm_provider, so that is what is checked.
    with pytest.raises(
        CustomModelCredentialError, match=_matches(CUSTOM_ENDPOINT_NOT_SUPPORTED)
    ):
        check_litellm_payload_credentials(
            {"model": "local-model", "custom_llm_provider": "custom"}, "openai"
        )


@pytest.mark.django_db
@pytest.mark.parametrize(
    "provider,api_key",
    [
        ("custom", {"api_key": USER_KEY, "api_base": API_BASE}),
        ("custom_synthetic", {"api_key": USER_KEY, "api_base": API_BASE}),
        ("custom", USER_KEY),
    ],
    ids=["custom-dict", "custom-suffix-dict", "custom-string"],
)
def test_evaluator_call_for_custom_endpoint_row_is_refused(
    monkeypatch, provider, api_key
):
    llm, provider_call = _evaluator(monkeypatch, provider, api_key)

    with pytest.raises(ValueError, match=_matches(CUSTOM_ENDPOINT_NOT_SUPPORTED)):
        llm.call_llm(PROMPT, provider)

    provider_call.assert_not_called()


@pytest.mark.parametrize(
    "api_key",
    [{"api_key": USER_KEY, "api_base": API_BASE}, USER_KEY],
    ids=["dict", "string"],
)
def test_image_run_for_custom_endpoint_row_is_refused(monkeypatch, api_key):
    generate = Mock()
    monkeypatch.setattr(litellm, "image_generation", generate)

    with pytest.raises(
        CustomModelCredentialError, match=_matches(CUSTOM_ENDPOINT_NOT_SUPPORTED)
    ):
        _image_handler(api_key, "custom")._image_generation_response(start_time=0.0)

    generate.assert_not_called()


# ---------------------------------------------------------------------------
# Image generation carries a string API key of its own
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "api_key",
    [dict(AWS_CONFIG), dict(SERVICE_ACCOUNT)],
    ids=["aws", "service-account"],
)
def test_image_run_with_a_credential_without_its_own_key_is_refused(
    monkeypatch, api_key
):
    generate = Mock()
    monkeypatch.setattr(litellm, "image_generation", generate)

    with pytest.raises(CustomModelCredentialError, match=_matches(API_KEY_REQUIRED)):
        _image_handler(api_key)._image_generation_response(start_time=0.0)

    generate.assert_not_called()


def test_image_run_with_saved_key_shape_sends_that_key(monkeypatch):
    # Stop right after the provider call; only its arguments matter here.
    generate = Mock(side_effect=RuntimeError("provider called"))
    monkeypatch.setattr(litellm, "image_generation", generate)

    with pytest.raises(RuntimeError, match="provider called"):
        _image_handler({"key": "k"})._image_generation_response(start_time=0.0)

    kwargs = generate.call_args.kwargs
    assert kwargs["api_key"] == "k"
    assert "key" not in kwargs
    assert "api_base" not in kwargs


@pytest.mark.parametrize(
    "api_key",
    [dict(AWS_CONFIG), dict(SERVICE_ACCOUNT)],
    ids=["aws", "service-account"],
)
def test_run_prompt_image_with_a_credential_without_its_own_key_is_refused(
    monkeypatch, api_key
):
    generate = Mock()
    monkeypatch.setattr(litellm, "image_generation", generate)
    prompt = _run_prompt(
        model="dall-e-3", output_format="image", content="Draw a lighthouse"
    )

    with pytest.raises(CustomModelCredentialError, match=_matches(API_KEY_REQUIRED)):
        prompt._image_generation_response(0.0, api_key, "openai")

    generate.assert_not_called()


def test_run_prompt_image_with_saved_key_shape_sends_that_key(monkeypatch):
    generate = Mock(side_effect=RuntimeError("provider called"))
    monkeypatch.setattr(litellm, "image_generation", generate)
    prompt = _run_prompt(
        model="dall-e-3", output_format="image", content="Draw a lighthouse"
    )

    with pytest.raises(RuntimeError, match="provider called"):
        prompt._image_generation_response(0.0, {"key": "k"}, "openai")

    kwargs = generate.call_args.kwargs
    assert kwargs["api_key"] == "k"
    assert "key" not in kwargs


def test_run_prompt_image_for_custom_endpoint_is_refused(monkeypatch):
    generate = Mock()
    monkeypatch.setattr(litellm, "image_generation", generate)
    prompt = _run_prompt(
        model="dall-e-3", output_format="image", content="Draw a lighthouse"
    )

    with pytest.raises(
        CustomModelCredentialError, match=_matches(CUSTOM_ENDPOINT_NOT_SUPPORTED)
    ):
        prompt._image_generation_response(
            0.0, {"api_key": USER_KEY, "api_base": API_BASE}, "custom"
        )

    generate.assert_not_called()


# ---------------------------------------------------------------------------
# Speech and transcription
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "api_key",
    [USER_KEY, {"api_key": USER_KEY}, None],
    ids=["string", "dict", "none"],
)
@pytest.mark.parametrize("provider", ["custom", "custom_synthetic", "Custom"])
def test_audio_key_for_custom_endpoint_is_refused(api_key, provider):
    with pytest.raises(
        CustomModelCredentialError, match=_matches(CUSTOM_ENDPOINT_NOT_SUPPORTED)
    ):
        audio_api_key(api_key, provider, "local-model")


def test_audio_key_returns_the_saved_string_key():
    assert audio_api_key({"api_key": USER_KEY}, "openai", "tts-1") == USER_KEY
    assert audio_api_key({"key": USER_KEY}, "openai", "whisper-1") == USER_KEY
    assert audio_api_key(USER_KEY, "openai", "tts-1") == USER_KEY
    assert audio_api_key(None, "openai", "tts-1") is None


@pytest.mark.parametrize(
    "api_key",
    [{}, dict(AWS_CONFIG), {"api_key": "   "}],
    ids=["empty", "aws", "blank"],
)
def test_audio_key_without_its_own_key_is_refused(api_key):
    with pytest.raises(CustomModelCredentialError, match=_matches(API_KEY_REQUIRED)):
        audio_api_key(api_key, "openai", "tts-1")


@pytest.mark.parametrize(
    "provider,model",
    [
        ("vertex_ai", "vertex_ai/chirp"),
        ("Vertex_AI", "chirp"),
        (None, "vertex_ai/chirp"),
        ("openai", "Vertex_AI/chirp"),
    ],
)
def test_audio_key_refuses_saved_vertex_credentials(provider, model):
    # Vertex AI speech and transcription never pass saved credentials on, so
    # the call would use the environment's credentials: a saved service
    # account or key is refused, and only a call with no credential goes on.
    for credentials in (dict(SERVICE_ACCOUNT), USER_KEY):
        with pytest.raises(
            CustomModelCredentialError, match=_matches(VERTEX_AUDIO_NOT_SUPPORTED)
        ):
            audio_api_key(credentials, provider, model)

    assert audio_api_key(None, provider, model) is None


def test_speech_params_carry_the_saved_string_key():
    context = ModelHandlerContext(
        model="tts-1",
        messages=[{"role": "user", "content": "Hello"}],
        organization_id="synthetic-org",
        output_format="audio",
        api_key={"api_key": USER_KEY},
        provider="openai",
    )

    params = SpeechAPIHandler(context)._build_speech_params("Hello")

    assert params["api_key"] == USER_KEY


def test_speech_params_for_custom_endpoint_are_refused():
    context = ModelHandlerContext(
        model="local-tts",
        messages=[{"role": "user", "content": "Hello"}],
        organization_id="synthetic-org",
        output_format="audio",
        api_key={"api_key": USER_KEY, "api_base": API_BASE},
        provider="custom",
    )

    with pytest.raises(
        CustomModelCredentialError, match=_matches(CUSTOM_ENDPOINT_NOT_SUPPORTED)
    ):
        SpeechAPIHandler(context)._build_speech_params("Hello")


# ---------------------------------------------------------------------------
# Providers whose endpoint needs its own key
# ---------------------------------------------------------------------------


def test_text_completion_endpoint_without_a_key_is_refused():
    with pytest.raises(CustomModelCredentialError, match=_matches(API_KEY_REQUIRED)):
        check_litellm_payload_credentials(
            {"api_base": "https://x"}, "text-completion-openai"
        )


def test_azure_endpoint_without_a_key_is_refused():
    with pytest.raises(CustomModelCredentialError, match=_matches(API_KEY_REQUIRED)):
        check_litellm_payload_credentials(
            {"azure_endpoint": "https://x", "api_key": "  "}, "azure"
        )


# ---------------------------------------------------------------------------
# Vertex AI through the evaluator
# ---------------------------------------------------------------------------


@pytest.mark.django_db
@pytest.mark.parametrize(
    "api_key",
    [
        dict(NOT_A_SERVICE_ACCOUNT),
        {"api_key": USER_KEY, "api_base": API_BASE},
        {**SERVICE_ACCOUNT, "private_key": ""},
        USER_KEY,
    ],
    ids=["project-only", "openai-shaped", "blank-private-key", "string-key"],
)
def test_evaluator_vertex_call_without_service_account_never_reaches_the_provider(
    monkeypatch, api_key
):
    llm, provider_call = _evaluator(monkeypatch, "vertex_ai", api_key)

    with pytest.raises(ValueError, match=_matches(VERTEX_CREDENTIALS_REQUIRED)):
        llm.call_llm(PROMPT, "vertex_ai")

    provider_call.assert_not_called()


@pytest.mark.django_db
def test_evaluator_vertex_call_sends_only_the_service_account(monkeypatch):
    row = {**SERVICE_ACCOUNT, "location": "us-central1", "display_name": "synthetic"}
    llm, provider_call = _evaluator(monkeypatch, "vertex_ai", row)

    assert llm.call_llm(PROMPT, "vertex_ai") == "ok"

    kwargs = provider_call.call_args.kwargs
    assert kwargs["custom_llm_provider"] == "vertex_ai"
    assert json.loads(kwargs["vertex_credentials"]) == SERVICE_ACCOUNT
    assert kwargs["vertex_location"] == "us-central1"
    assert "api_key" not in kwargs
    assert "api_base" not in kwargs


# ---------------------------------------------------------------------------
# RunPrompt payload guards
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "api_key",
    ["synthetic-key", dict(NOT_A_SERVICE_ACCOUNT), {"api_key": USER_KEY}],
    ids=["string-key", "project-only", "api-key-dict"],
)
def test_run_prompt_payload_for_vertex_without_service_account_is_refused(api_key):
    prompt = _run_prompt(model=f"vertex_ai/{VERTEX_MODEL}")

    with pytest.raises(
        CustomModelCredentialError, match=_matches(VERTEX_CREDENTIALS_REQUIRED)
    ):
        prompt._create_payload("vertex_ai", api_key)


def test_run_prompt_payload_for_vertex_service_account_builds_credentials():
    payload = _run_prompt(model=f"vertex_ai/{VERTEX_MODEL}")._create_payload(
        "vertex_ai", {**SERVICE_ACCOUNT, "location": "us-central1"}
    )

    assert json.loads(payload["vertex_credentials"]) == SERVICE_ACCOUNT
    assert payload["vertex_location"] == "us-central1"
    assert "api_key" not in payload


def test_run_prompt_payload_accepts_an_openai_key():
    # A string key keeps the model name as given and is pinned to its own
    # provider; a saved dict key routes it as openai/<model>.
    from_string = _run_prompt()._create_payload("openai", USER_KEY)
    from_dict = _run_prompt()._create_payload("openai", {"key": USER_KEY})

    assert from_string["api_key"] == USER_KEY
    assert from_string["model"] == "gpt-4o"
    assert from_string["custom_llm_provider"] == "openai"
    assert from_dict["api_key"] == USER_KEY
    assert from_dict["model"] == "openai/gpt-4o"
    assert "key" not in from_dict


def test_run_prompt_payload_for_custom_is_left_to_the_endpoint_handler():
    payload = _run_prompt(model="local-model")._create_payload(
        "custom", {"api_base": API_BASE, "headers": {}}
    )

    assert payload["custom_llm_provider"] == "custom"


# ---------------------------------------------------------------------------
# Save-time refusal
# ---------------------------------------------------------------------------


@pytest.mark.django_db
@pytest.mark.parametrize(
    "provider,config_json,model_name",
    [
        (
            "bedrock",
            {**AWS_CONFIG, "aws_profile_name": "synthetic-profile"},
            BEDROCK_MODEL,
        ),
        ("bedrock", {**AWS_CONFIG, "custom_llm_provider": "openai"}, BEDROCK_MODEL),
        ("openai", {"key": USER_KEY, "custom_llm_provider": "azure"}, "local-llama"),
        ("openai", {"key": USER_KEY, "base_url": API_BASE}, "local-llama"),
    ],
    ids=[
        "bedrock-profile",
        "bedrock-provider-override",
        "openai-provider-override",
        "openai-base-url",
    ],
)
def test_create_with_disallowed_settings_is_refused(
    auth_client, organization, completion, provider, config_json, model_name
):
    response = auth_client.post(
        CREATE_URL, _create_body(provider, config_json, model_name), format="json"
    )

    assert response.status_code == 400, response.data
    assert DISALLOWED_CREDENTIAL_FIELDS in str(response.data)
    completion.assert_not_called()
    assert not CustomAIModel.no_workspace_objects.filter(
        organization=organization, user_model_id=model_name
    ).exists()


@pytest.mark.django_db
@pytest.mark.parametrize(
    "provider,saved_config,config_json,model_name",
    [
        (
            "bedrock",
            dict(AWS_CONFIG),
            {**AWS_CONFIG, "aws_profile_name": "synthetic-profile"},
            BEDROCK_MODEL,
        ),
        (
            "openai",
            {"key": USER_KEY},
            {"key": USER_KEY, "custom_llm_provider": "azure"},
            "local-llama",
        ),
    ],
    ids=["bedrock-profile", "openai-provider-override"],
)
def test_edit_with_disallowed_settings_is_refused(
    auth_client,
    organization,
    workspace,
    user,
    completion,
    provider,
    saved_config,
    config_json,
    model_name,
):
    model = _saved_model(
        organization, workspace, user, provider, dict(saved_config), model_name
    )

    response = auth_client.patch(
        EDIT_URL, {"id": str(model.id), "config_json": config_json}, format="json"
    )

    assert response.status_code == 400, response.data
    assert DISALLOWED_CREDENTIAL_FIELDS in str(response.data)
    completion.assert_not_called()
    assert CustomAIModel.objects.get(id=model.id).actual_json == saved_config


@pytest.mark.django_db
@pytest.mark.parametrize(
    "body",
    [
        {
            "provider": "bedrock",
            "config_json": {
                "aws_role_name": "synthetic-role",
                "aws_region_name": "us-east-1",
            },
        },
        {
            "provider": "bedrock",
            "key": json.dumps(
                {"aws_role_name": "synthetic-role", "aws_region_name": "us-east-1"}
            ),
        },
        {
            "provider": "bedrock",
            "config_json": {**AWS_CONFIG, "aws_profile_name": "synthetic-profile"},
        },
    ],
    ids=["role-without-keys", "role-without-keys-as-key-text", "profile"],
)
def test_provider_key_with_disallowed_settings_is_refused(
    auth_client, organization, body
):
    response = auth_client.post(API_KEYS_URL, body, format="json")

    assert response.status_code == 400, response.data
    assert DISALLOWED_CREDENTIAL_FIELDS in str(response.data)
    assert not ApiKey.no_workspace_objects.filter(
        organization=organization, provider="bedrock"
    ).exists()


@pytest.mark.django_db
def test_provider_key_with_a_role_next_to_access_keys_is_refused(
    auth_client, organization
):
    config = {**AWS_CONFIG, "aws_role_name": "synthetic-role"}

    response = auth_client.post(
        API_KEYS_URL,
        {"provider": "bedrock", "key": json.dumps(config)},
        format="json",
    )

    assert response.status_code == 400, response.data
    assert DISALLOWED_CREDENTIAL_FIELDS in str(response.data)
    assert not ApiKey.no_workspace_objects.filter(
        organization=organization, provider="bedrock"
    ).exists()


# ---------------------------------------------------------------------------
# Run-time drop of settings saved before the save-time check
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_evaluator_drops_a_saved_profile_and_logs_its_name(monkeypatch, credential_log):
    llm, provider_call = _evaluator(
        monkeypatch, "bedrock", {**AWS_CONFIG, "aws_profile_name": "synthetic-profile"}
    )

    assert llm.call_llm(PROMPT, "bedrock") == "ok"

    kwargs = provider_call.call_args.kwargs
    assert "aws_profile_name" not in kwargs
    assert {name: kwargs.get(name) for name in AWS_CONFIG} == AWS_CONFIG
    credential_log.warning.assert_called_once_with(
        "credential_fields_dropped",
        provider="bedrock",
        site="call_llm",
        fields=["aws_profile_name"],
    )
    # Only the setting's name is logged, never its value.
    assert "synthetic-profile" not in str(credential_log.warning.call_args)


def test_run_prompt_drops_a_saved_profile_and_logs_its_name(credential_log):
    payload = _run_prompt(model=BEDROCK_MODEL)._create_payload(
        "bedrock", {**AWS_CONFIG, "aws_profile_name": "synthetic-profile"}
    )

    assert "aws_profile_name" not in payload
    credential_log.warning.assert_called_once_with(
        "credential_fields_dropped",
        provider="bedrock",
        site="run_prompt_payload",
        fields=["aws_profile_name"],
    )


# ---------------------------------------------------------------------------
# Vertex AI service accounts sign in only at Google's own addresses
# ---------------------------------------------------------------------------

GOOGLE_SIGN_IN = {
    "token_uri": "https://oauth2.googleapis.com/token",
    "auth_uri": "https://accounts.google.com/o/oauth2/auth",
    "universe_domain": "googleapis.com",
}
# A saved key whose sign-in addresses point somewhere other than Google.
SIGNS_IN_ELSEWHERE = {
    **SERVICE_ACCOUNT,
    "token_uri": "https://sign-in.example.test/token",
    "auth_uri": "https://sign-in.example.test/auth",
    "universe_domain": "example.test",
}
# Text from the token endpoint's reply; it must never reach the user.
ENDPOINT_REPLY = "endpoint-reply-text-7f3a"


def _sign_in_addresses(vertex_credentials):
    credentials = json.loads(vertex_credentials)
    return {field: credentials.get(field) for field in GOOGLE_SIGN_IN}


def _sign_in_failure():
    """A failed token exchange as LiteLLM raises it.

    google-auth raises RefreshError with the endpoint's reply. LiteLLM raises
    its own error while handling it, with no explicit cause, so the
    RefreshError is reachable only as the wrapper's ``__context__``.
    """
    try:
        try:
            raise RefreshError(
                f"invalid_grant: {ENDPOINT_REPLY}",
                {"error": "invalid_grant", "error_description": ENDPOINT_REPLY},
            )
        except RefreshError as error:
            raise litellm.APIConnectionError(  # noqa: B904
                message=f"{error}",
                llm_provider="vertex_ai",
                model=VERTEX_MODEL,
            )
    except litellm.APIConnectionError as wrapper:
        return wrapper


def _assert_fixed_message(text):
    assert text == VERTEX_SIGN_IN_FAILED
    assert ENDPOINT_REPLY not in text


@pytest.mark.parametrize(
    "saved",
    [
        dict(SIGNS_IN_ELSEWHERE),
        {"config_json": dict(SIGNS_IN_ELSEWHERE)},
        json.dumps(SIGNS_IN_ELSEWHERE),
        {
            field: value
            for field, value in SERVICE_ACCOUNT.items()
            if field not in GOOGLE_SIGN_IN
        },
    ],
    ids=["flat", "wrapped", "json-string", "addresses-not-saved"],
)
def test_service_account_info_always_uses_googles_sign_in_addresses(saved):
    info = service_account_info(saved)

    assert {field: info[field] for field in GOOGLE_SIGN_IN} == GOOGLE_SIGN_IN
    assert info["private_key"] == SERVICE_ACCOUNT["private_key"]
    assert info["client_email"] == SERVICE_ACCOUNT["client_email"]
    assert info["project_id"] == SERVICE_ACCOUNT["project_id"]


def test_vertex_sign_in_failure_is_recognised_through_the_exception_context():
    assert vertex_sign_in_failed(_sign_in_failure())

    try:
        try:
            raise TransportError("token request did not complete")
        except TransportError:
            raise litellm.APIConnectionError(  # noqa: B904
                message="token request did not complete",
                llm_provider="vertex_ai",
                model=VERTEX_MODEL,
            )
    except litellm.APIConnectionError as wrapper:
        assert vertex_sign_in_failed(wrapper)


def test_other_provider_errors_keep_their_own_text():
    try:
        try:
            raise ValueError("unrelated")
        except ValueError:
            raise litellm.APIConnectionError(  # noqa: B904
                message="connection reset",
                llm_provider="vertex_ai",
                model=VERTEX_MODEL,
            )
    except litellm.APIConnectionError as wrapper:
        assert not vertex_sign_in_failed(wrapper)
    assert not vertex_sign_in_failed(RuntimeError("unrelated"))


# Caller 1: RunPrompt's own payload (the run-prompt path used while the new
# handlers are switched off).


def test_run_prompt_payload_signs_in_at_googles_address():
    payload = _run_prompt(model=f"vertex_ai/{VERTEX_MODEL}")._create_payload(
        "vertex_ai", dict(SIGNS_IN_ELSEWHERE)
    )

    assert _sign_in_addresses(payload["vertex_credentials"]) == GOOGLE_SIGN_IN


@pytest.mark.django_db
def test_run_prompt_sign_in_failure_shows_the_fixed_message(monkeypatch):
    from agentic_eval.core_evals.run_prompt.litellm_response import RunPrompt

    monkeypatch.setattr(
        LiteLLMModelManager, "get_provider", lambda *_args, **_kwargs: "vertex_ai"
    )
    monkeypatch.setattr(
        LiteLLMModelManager,
        "get_api_key",
        lambda *_args, **_kwargs: dict(SIGNS_IN_ELSEWHERE),
    )
    provider_call = Mock(side_effect=_sign_in_failure())
    monkeypatch.setattr(litellm, "completion", provider_call)
    prompt = RunPrompt(
        model=f"vertex_ai/{VERTEX_MODEL}",
        messages=[{"role": "user", "content": "Say hello"}],
        organization_id=None,
        output_format="string",
        temperature=None,
        frequency_penalty=None,
        presence_penalty=None,
        max_tokens=None,
        top_p=None,
        response_format=None,
        tool_choice=None,
        tools=None,
    )

    with pytest.raises(Exception, match=_matches(VERTEX_SIGN_IN_FAILED)) as caught:
        prompt._litellm_response_old()

    _assert_fixed_message(str(caught.value))
    sent = provider_call.call_args.kwargs["vertex_credentials"]
    assert _sign_in_addresses(sent) == GOOGLE_SIGN_IN


# Caller 2: the run-prompt handlers' PayloadBuilder.


def test_payload_builder_signs_in_at_googles_address():
    payload = _add_api_key(
        "vertex_ai", {"config_json": dict(SIGNS_IN_ELSEWHERE)}, model=VERTEX_MODEL
    )

    assert _sign_in_addresses(payload["vertex_credentials"]) == GOOGLE_SIGN_IN


@pytest.mark.django_db
@pytest.mark.parametrize("streaming", [False, True], ids=["regular", "streamed"])
def test_run_prompt_handler_sign_in_failure_shows_the_fixed_message(
    monkeypatch, streaming
):
    ws_manager = MagicMock()
    ws_manager.is_streaming_stopped.return_value = False
    handler = LLMHandler(
        ModelHandlerContext(
            model=VERTEX_MODEL,
            messages=[{"role": "user", "content": "Hello"}],
            organization_id="synthetic-org",
            api_key={"config_json": dict(SIGNS_IN_ELSEWHERE)},
            provider="vertex_ai",
            ws_manager=ws_manager,
            template_id="template-id",
            version="v1",
            result_index=0,
            num_results=1,
        )
    )
    provider_call = Mock(side_effect=_sign_in_failure())
    monkeypatch.setattr(litellm, "completion", provider_call)

    with pytest.raises(Exception, match=_matches(VERTEX_SIGN_IN_FAILED)) as caught:
        handler.execute_sync(streaming=streaming)

    _assert_fixed_message(str(caught.value))
    sent = provider_call.call_args.kwargs["vertex_credentials"]
    assert _sign_in_addresses(sent) == GOOGLE_SIGN_IN
    if streaming:
        streamed = ws_manager.send_error_message.call_args.kwargs["error"]
        cached = ws_manager.set_cached_response.call_args.kwargs["response_data"]
        _assert_fixed_message(streamed)
        _assert_fixed_message(cached["error"])


# Caller 3: validation when a custom model is created or edited.


def test_validation_signs_in_at_googles_address(completion):
    result = validate_model_working(
        f"vertex_ai/{VERTEX_MODEL}",
        {"config_json": dict(SIGNS_IN_ELSEWHERE)},
        "vertex_ai",
    )

    assert result == "ok"
    sent = completion.call_args.kwargs["vertex_credentials"]
    assert _sign_in_addresses(sent) == GOOGLE_SIGN_IN


def test_validation_sign_in_failure_shows_the_fixed_message(completion):
    completion.side_effect = _sign_in_failure()

    result = validate_model_working(
        f"vertex_ai/{VERTEX_MODEL}",
        {"config_json": dict(SIGNS_IN_ELSEWHERE)},
        "vertex_ai",
    )

    assert isinstance(result, Exception)
    _assert_fixed_message(str(result))


@pytest.mark.django_db
def test_create_vertex_sign_in_failure_returns_the_fixed_message(
    auth_client, organization, completion, sdk_available
):
    completion.side_effect = _sign_in_failure()

    response = auth_client.post(
        CREATE_URL,
        _create_body("vertex_ai", dict(SIGNS_IN_ELSEWHERE), VERTEX_MODEL),
        format="json",
    )

    assert response.status_code == 400, response.data
    assert VERTEX_SIGN_IN_FAILED in str(response.data)
    assert ENDPOINT_REPLY not in str(response.data)
    sent = completion.call_args.kwargs["vertex_credentials"]
    assert _sign_in_addresses(sent) == GOOGLE_SIGN_IN
    assert not CustomAIModel.no_workspace_objects.filter(
        organization=organization, provider="vertex_ai"
    ).exists()


# Caller 4: evaluator calls through LLM.call_llm.


@pytest.mark.django_db
def test_evaluator_signs_in_at_googles_address(monkeypatch):
    llm, provider_call = _evaluator(monkeypatch, "vertex_ai", dict(SIGNS_IN_ELSEWHERE))

    assert llm.call_llm(PROMPT, "vertex_ai") == "ok"

    sent = provider_call.call_args.kwargs["vertex_credentials"]
    assert _sign_in_addresses(sent) == GOOGLE_SIGN_IN


@pytest.mark.django_db
def test_evaluator_sign_in_failure_shows_the_fixed_message(monkeypatch):
    llm, provider_call = _evaluator(monkeypatch, "vertex_ai", dict(SIGNS_IN_ELSEWHERE))
    provider_call.side_effect = _sign_in_failure()

    with pytest.raises(ValueError) as caught:
        llm.call_llm(PROMPT, "vertex_ai")

    expected = f"LLM call failed (local-model): {VERTEX_SIGN_IN_FAILED}"
    assert str(caught.value) == expected
    assert ENDPOINT_REPLY not in str(caught.value)


# The saved Vertex AI location becomes part of the address Vertex AI is called
# at, so only "global" or a region name is used; anything else is turned away
# with one fixed message instead of falling back on a default region.

NOT_A_REGION = ["us-central1.example.test", "example.test/v1#", "US-CENTRAL1", "-1"]


@pytest.mark.parametrize("location", ["us-central1", "europe-west4", "global"])
def test_a_region_name_is_used_as_saved(location):
    config = {**SERVICE_ACCOUNT, "location": location}

    assert vertex_location(config) == location
    assert vertex_location({"config_json": config}) == location
    assert custom_model_credential_error("vertex_ai", config) is None
    payload = _add_api_key("vertex_ai", config, model=VERTEX_MODEL)
    assert payload["vertex_location"] == location


@pytest.mark.parametrize("location", NOT_A_REGION)
def test_a_saved_location_that_is_not_a_region_is_turned_away(location):
    config = {**SERVICE_ACCOUNT, "location": location}

    with pytest.raises(CustomModelCredentialError) as caught:
        vertex_location({"config_json": config})
    assert str(caught.value) == VERTEX_LOCATION_INVALID
    assert custom_model_credential_error("vertex_ai", config) == (
        VERTEX_LOCATION_INVALID
    )
    with pytest.raises(CustomModelCredentialError, match="location is not valid"):
        _add_api_key("vertex_ai", config, model=VERTEX_MODEL)


@pytest.mark.parametrize("location", NOT_A_REGION)
def test_validation_turns_away_a_location_that_is_not_a_region(completion, location):
    result = validate_model_working(
        f"vertex_ai/{VERTEX_MODEL}",
        {"config_json": {**SERVICE_ACCOUNT, "location": location}},
        "vertex_ai",
    )

    assert isinstance(result, Exception)
    assert str(result) == VERTEX_LOCATION_INVALID
    completion.assert_not_called()
