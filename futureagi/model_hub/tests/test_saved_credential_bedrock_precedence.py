"""Which Bedrock credential a custom model is validated and run with.

LiteLLM sends a Bedrock API key as a bearer token, ahead of AWS access keys.
So a filled saved key wins: create, edit and validation check that key with
its region, and every run-time payload carries only the key and its region,
never the access keys saved next to it. A blank key is no key, and the AWS
access keys are used. Two different filled keys (a top-level key, ``key`` or
``api_key``) are refused before any provider call; one key given twice is
not.
"""

import sys
import types
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from agentic_eval.core_evals.run_prompt.litellm_models import LiteLLMModelManager
from agentic_eval.core_evals.run_prompt.runprompt_handlers.utils import payload_builder
from model_hub.models.custom_models import CustomAIModel
from model_hub.utils.custom_model_credentials import (
    BEDROCK_API_KEYS_CONFLICT,
    aws_credential_kwargs,
    normalize_saved_key_config,
)

CREATE_URL = "/model-hub/custom_models/create/"
EDIT_URL = "/model-hub/custom_models/edit/"
SYNTHETIC_KEY = "synthetic-key"
NEW_KEY = "synthetic-new-key"
REGION = "us-east-1"
BEDROCK_MODEL = "anthropic.claude-3-haiku-20240307-v1:0"
AWS_CONFIG = {
    "aws_access_key_id": "AKIAEXAMPLE",
    "aws_secret_access_key": "secret-example",
    "aws_region_name": REGION,
}
ACCESS_KEY_FIELDS = (
    "aws_access_key_id",
    "aws_secret_access_key",
    "aws_session_token",
)
SAME_KEY_TWICE = {
    "key": SYNTHETIC_KEY,
    "api_key": SYNTHETIC_KEY,
    "aws_region_name": REGION,
}
TWO_KEYS = {"key": SYNTHETIC_KEY, "api_key": NEW_KEY, "aws_region_name": REGION}
PROMPT = [{"role": "user", "content": "Score this."}]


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


def _create_body(config_json, key=None):
    body = {
        "model_provider": "bedrock",
        "model_name": BEDROCK_MODEL,
        "input_token_cost": 0,
        "output_token_cost": 0,
        "config_json": config_json,
    }
    if key is not None:
        body["key"] = key
    return body


def _saved_model(organization, workspace, user, key_config):
    return CustomAIModel.objects.create(
        user_model_id=BEDROCK_MODEL,
        provider="bedrock",
        input_token_cost=0,
        output_token_cost=0,
        organization=organization,
        workspace=workspace,
        user=user,
        key_config=key_config,
    )


def _saved_rows(organization):
    return CustomAIModel.no_workspace_objects.filter(
        organization=organization, user_model_id=BEDROCK_MODEL
    )


def _validate(monkeypatch, config):
    from model_hub.utils.utils import validate_model_working

    provider_call = Mock(return_value=_completion_response())
    monkeypatch.setattr("model_hub.utils.utils.litellm.completion", provider_call)
    return validate_model_working(BEDROCK_MODEL, config, "bedrock"), provider_call


def _assert_validated_with_the_key(provider_call, key):
    provider_call.assert_called_once()
    kwargs = provider_call.call_args.kwargs
    assert kwargs["custom_llm_provider"] == "bedrock"
    assert kwargs["api_key"] == key
    assert kwargs["aws_region_name"] == REGION
    for field in ACCESS_KEY_FIELDS:
        assert field not in kwargs


def _assert_validated_with_aws_keys(provider_call):
    provider_call.assert_called_once()
    kwargs = provider_call.call_args.kwargs
    assert kwargs["custom_llm_provider"] == "bedrock"
    for field, value in AWS_CONFIG.items():
        assert kwargs[field] == value
    assert "api_key" not in kwargs


def _evaluator_kwargs(monkeypatch, saved):
    from agentic_eval.core.llm.llm import LLM

    monkeypatch.setattr(LLM, "_init_client", lambda *_: None)
    monkeypatch.setattr(LLM, "_requires_managed_transport", lambda *_: False)
    # No gateway client, so the call goes to LiteLLM.
    gateway_module = types.ModuleType("ee.usage.services.gateway_llm_client")
    gateway_module.get_gateway_client = lambda: None
    monkeypatch.setitem(
        sys.modules, "ee.usage.services.gateway_llm_client", gateway_module
    )
    provider_call = Mock(return_value=_completion_response())
    monkeypatch.setattr("agentic_eval.core.llm.llm.litellm.completion", provider_call)
    llm = LLM(provider="bedrock", model_name=BEDROCK_MODEL, api_key=dict(saved))

    assert llm.call_llm(PROMPT, "bedrock") == "ok"

    provider_call.assert_called_once()
    return provider_call.call_args.kwargs


def _assert_runs_on_the_key(monkeypatch, saved, key):
    """The saved row's run-time payloads carry the key and region only."""
    assert aws_credential_kwargs(saved, "bedrock") == {
        "api_key": key,
        "aws_region_name": REGION,
    }
    # Run-prompt callers unwrap the saved row before building the payload.
    payload = {"model": BEDROCK_MODEL}
    payload_builder.PayloadBuilder._add_api_key(
        payload, "bedrock", normalize_saved_key_config(dict(saved))
    )
    evaluator_kwargs = _evaluator_kwargs(monkeypatch, saved)

    for kwargs in (payload, evaluator_kwargs):
        assert kwargs["custom_llm_provider"] == "bedrock"
        assert kwargs["api_key"] == key
        assert kwargs["aws_region_name"] == REGION
        for field in ACCESS_KEY_FIELDS:
            assert field not in kwargs


# ---------------------------------------------------------------------------
# The run-time credential copy
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("field", ["key", "api_key"])
def test_saved_key_next_to_aws_keys_runs_as_the_key_and_region(field):
    saved = {field: SYNTHETIC_KEY, **AWS_CONFIG, "aws_session_token": "synthetic"}

    assert aws_credential_kwargs(saved, "bedrock") == {
        "api_key": SYNTHETIC_KEY,
        "aws_region_name": REGION,
    }


def test_blank_api_key_falls_back_to_the_saved_key():
    saved = {"api_key": "", "key": SYNTHETIC_KEY, **AWS_CONFIG}

    assert aws_credential_kwargs(saved, "bedrock") == {
        "api_key": SYNTHETIC_KEY,
        "aws_region_name": REGION,
    }


@pytest.mark.parametrize("blank", ["", "   ", None], ids=["empty", "spaces", "none"])
@pytest.mark.parametrize("field", ["key", "api_key"])
def test_blank_key_next_to_aws_keys_runs_on_the_aws_keys(field, blank):
    saved = {field: blank, **AWS_CONFIG}

    assert aws_credential_kwargs(saved, "bedrock") == AWS_CONFIG


def test_sagemaker_row_with_a_key_still_signs_with_its_aws_keys():
    saved = {"key": SYNTHETIC_KEY, **AWS_CONFIG}

    assert aws_credential_kwargs(saved, "sagemaker") == AWS_CONFIG


# ---------------------------------------------------------------------------
# Validation checks the credential that will run
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("blank", ["", None], ids=["empty", "none"])
@pytest.mark.parametrize("field", ["key", "api_key"])
def test_validation_of_a_blank_key_next_to_aws_keys_uses_the_aws_keys(
    monkeypatch, field, blank
):
    result, provider_call = _validate(monkeypatch, {field: blank, **AWS_CONFIG})

    assert result == "ok"
    _assert_validated_with_aws_keys(provider_call)


def test_validation_of_a_key_next_to_aws_keys_uses_only_the_key(monkeypatch):
    result, provider_call = _validate(
        monkeypatch, {"api_key": SYNTHETIC_KEY, **AWS_CONFIG}
    )

    # The key path returns None once the provider call succeeds.
    assert result is None
    _assert_validated_with_the_key(provider_call, SYNTHETIC_KEY)


def test_validation_of_two_different_keys_is_refused(monkeypatch):
    result, provider_call = _validate(monkeypatch, dict(TWO_KEYS))

    assert isinstance(result, Exception)
    assert str(result) == BEDROCK_API_KEYS_CONFLICT
    provider_call.assert_not_called()


def test_validation_of_one_key_given_twice_uses_that_key(monkeypatch):
    result, provider_call = _validate(monkeypatch, dict(SAME_KEY_TWICE))

    assert result is None
    _assert_validated_with_the_key(provider_call, SYNTHETIC_KEY)


# ---------------------------------------------------------------------------
# Create
# ---------------------------------------------------------------------------


@pytest.mark.django_db
@pytest.mark.parametrize("field", ["key", "api_key"])
def test_create_with_a_key_and_aws_keys_validates_and_runs_on_the_key(
    monkeypatch, auth_client, organization, completion, field
):
    config_json = {field: SYNTHETIC_KEY, **AWS_CONFIG}

    response = auth_client.post(CREATE_URL, _create_body(config_json), format="json")

    assert response.status_code == 200, response.data
    _assert_validated_with_the_key(completion, SYNTHETIC_KEY)
    saved = _saved_rows(organization).get()
    assert saved.provider == "bedrock"
    assert saved.actual_json == config_json
    _assert_runs_on_the_key(monkeypatch, saved.actual_json, SYNTHETIC_KEY)


@pytest.mark.django_db
@pytest.mark.parametrize(
    "config_json, key",
    [
        ({"api_key": NEW_KEY, "aws_region_name": REGION}, SYNTHETIC_KEY),
        (dict(TWO_KEYS), None),
        ({"api_key": NEW_KEY, **AWS_CONFIG}, SYNTHETIC_KEY),
    ],
    ids=[
        "top-level-key-and-api-key",
        "key-and-api-key",
        "top-level-key-and-api-key-with-aws-keys",
    ],
)
def test_create_with_two_different_keys_is_refused(
    auth_client, organization, completion, config_json, key
):
    response = auth_client.post(
        CREATE_URL, _create_body(config_json, key=key), format="json"
    )

    assert response.status_code == 400, response.data
    assert BEDROCK_API_KEYS_CONFLICT in str(response.data)
    completion.assert_not_called()
    assert not _saved_rows(organization).exists()


@pytest.mark.django_db
def test_create_with_a_top_level_key_and_a_region_saves_both(
    monkeypatch, auth_client, organization, completion
):
    response = auth_client.post(
        CREATE_URL,
        _create_body({"aws_region_name": REGION}, key=SYNTHETIC_KEY),
        format="json",
    )

    assert response.status_code == 200, response.data
    _assert_validated_with_the_key(completion, SYNTHETIC_KEY)
    saved = _saved_rows(organization).get()
    assert saved.actual_json == {"aws_region_name": REGION, "key": SYNTHETIC_KEY}
    _assert_runs_on_the_key(monkeypatch, saved.actual_json, SYNTHETIC_KEY)


@pytest.mark.django_db
def test_create_with_an_api_key_and_a_region_validates_with_that_key(
    monkeypatch, auth_client, organization, completion
):
    config_json = {"api_key": SYNTHETIC_KEY, "aws_region_name": REGION}

    response = auth_client.post(CREATE_URL, _create_body(config_json), format="json")

    assert response.status_code == 200, response.data
    _assert_validated_with_the_key(completion, SYNTHETIC_KEY)
    saved = _saved_rows(organization).get()
    assert saved.actual_json == config_json
    _assert_runs_on_the_key(monkeypatch, saved.actual_json, SYNTHETIC_KEY)


@pytest.mark.django_db
@pytest.mark.parametrize(
    "config_json, key",
    [
        (dict(SAME_KEY_TWICE), None),
        ({"api_key": SYNTHETIC_KEY, "aws_region_name": REGION}, SYNTHETIC_KEY),
    ],
    ids=["key-and-api-key", "top-level-key-and-api-key"],
)
def test_create_with_one_key_given_twice_is_not_a_conflict(
    monkeypatch, auth_client, organization, completion, config_json, key
):
    response = auth_client.post(
        CREATE_URL, _create_body(config_json, key=key), format="json"
    )

    assert response.status_code == 200, response.data
    _assert_validated_with_the_key(completion, SYNTHETIC_KEY)
    saved = _saved_rows(organization).get()
    _assert_runs_on_the_key(monkeypatch, saved.actual_json, SYNTHETIC_KEY)


# ---------------------------------------------------------------------------
# Edit
# ---------------------------------------------------------------------------


@pytest.mark.django_db
@pytest.mark.parametrize("blank", ["", None], ids=["empty", "none"])
@pytest.mark.parametrize("field", ["key", "api_key"])
def test_edit_with_a_blank_key_and_aws_keys_validates_with_the_aws_keys(
    auth_client, organization, workspace, user, completion, field, blank
):
    model = _saved_model(organization, workspace, user, dict(AWS_CONFIG))

    response = auth_client.patch(
        EDIT_URL,
        {"id": str(model.id), "config_json": {field: blank, **AWS_CONFIG}},
        format="json",
    )

    assert response.status_code == 200, response.data
    _assert_validated_with_aws_keys(completion)
    saved = CustomAIModel.objects.get(id=model.id)
    assert aws_credential_kwargs(saved.actual_json, "bedrock") == AWS_CONFIG


@pytest.mark.django_db
@pytest.mark.parametrize("field", ["key", "api_key"])
def test_edit_with_a_key_and_aws_keys_validates_and_runs_on_the_key(
    monkeypatch, auth_client, organization, workspace, user, completion, field
):
    model = _saved_model(organization, workspace, user, dict(AWS_CONFIG))
    config_json = {field: SYNTHETIC_KEY, **AWS_CONFIG}

    response = auth_client.patch(
        EDIT_URL, {"id": str(model.id), "config_json": config_json}, format="json"
    )

    assert response.status_code == 200, response.data
    _assert_validated_with_the_key(completion, SYNTHETIC_KEY)
    saved = CustomAIModel.objects.get(id=model.id)
    assert saved.actual_json == config_json
    _assert_runs_on_the_key(monkeypatch, saved.actual_json, SYNTHETIC_KEY)


@pytest.mark.django_db
@pytest.mark.parametrize(
    "config_json, key",
    [
        ({"api_key": NEW_KEY, "aws_region_name": REGION}, SYNTHETIC_KEY),
        (dict(TWO_KEYS), None),
    ],
    ids=["top-level-key-and-api-key", "key-and-api-key"],
)
def test_edit_with_two_different_keys_is_refused(
    auth_client, organization, workspace, user, completion, config_json, key
):
    stored = {"key": SYNTHETIC_KEY, "aws_region_name": REGION}
    model = _saved_model(organization, workspace, user, dict(stored))
    body = {"id": str(model.id), "config_json": config_json}
    if key is not None:
        body["key"] = key

    response = auth_client.patch(EDIT_URL, body, format="json")

    assert response.status_code == 400, response.data
    assert BEDROCK_API_KEYS_CONFLICT in str(response.data)
    completion.assert_not_called()
    assert CustomAIModel.objects.get(id=model.id).actual_json == stored


@pytest.mark.django_db
def test_edit_with_one_key_given_twice_is_not_a_conflict(
    monkeypatch, auth_client, organization, workspace, user, completion
):
    model = _saved_model(organization, workspace, user, dict(AWS_CONFIG))
    config_json = dict(SAME_KEY_TWICE)

    response = auth_client.patch(
        EDIT_URL, {"id": str(model.id), "config_json": config_json}, format="json"
    )

    assert response.status_code == 200, response.data
    _assert_validated_with_the_key(completion, SYNTHETIC_KEY)
    saved = CustomAIModel.objects.get(id=model.id)
    assert saved.actual_json == config_json
    _assert_runs_on_the_key(monkeypatch, saved.actual_json, SYNTHETIC_KEY)


# ---------------------------------------------------------------------------
# The run-prompt handler path
# ---------------------------------------------------------------------------


@pytest.mark.django_db
@pytest.mark.parametrize("run_async", [False, True], ids=["sync", "async"])
def test_run_prompt_handler_path_sends_only_the_saved_key_and_region(
    monkeypatch, run_async
):
    # Drives _litellm_response_new and its async twin, which unwrap the saved
    # row, up to the handler. The handler is replaced by a stand-in that runs
    # the real payload builder (PayloadBuilder._add_api_key, which the
    # handlers' payload build calls) on the provider and key it receives.
    from asgiref.sync import async_to_sync

    from agentic_eval.core_evals.run_prompt import litellm_response

    saved = {"key": SYNTHETIC_KEY, **AWS_CONFIG}
    monkeypatch.setattr(
        LiteLLMModelManager, "get_provider", lambda *_args, **_kwargs: "bedrock"
    )
    monkeypatch.setattr(
        LiteLLMModelManager, "get_api_key", lambda *_args, **_kwargs: dict(saved)
    )
    received = []
    payloads = []
    result = SimpleNamespace(failure=None, to_value_info=lambda: ("ok", {}))

    async def execute_async(streaming=False):
        return result

    def create_handler(context):
        received.append(context.api_key)
        payload = {"model": context.model}
        payload_builder.PayloadBuilder._add_api_key(
            payload, context.provider, context.api_key
        )
        payloads.append(payload)
        return SimpleNamespace(
            execute_sync=lambda streaming=False: result, execute_async=execute_async
        )

    monkeypatch.setattr(
        litellm_response,
        "ModelHandlerFactory",
        SimpleNamespace(create_handler=create_handler),
    )
    prompt = litellm_response.RunPrompt(
        model=BEDROCK_MODEL,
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

    if run_async:
        assert async_to_sync(prompt._litellm_response_async_new)() == ("ok", {})
    else:
        assert prompt._litellm_response_new() == ("ok", {})

    unwrapped = {"api_key": SYNTHETIC_KEY, **AWS_CONFIG}
    assert received == [unwrapped]
    assert prompt.api_key == unwrapped
    assert payloads == [
        {
            "model": BEDROCK_MODEL,
            "custom_llm_provider": "bedrock",
            "api_key": SYNTHETIC_KEY,
            "aws_region_name": REGION,
        }
    ]
