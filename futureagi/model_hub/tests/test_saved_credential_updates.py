"""Saved credentials are checked again on update and at every call site.

* An update that keeps the stored credential (for example one that changes
  only the provider) checks it against the provider the row ends up with.
* A plain string key is never a credential for a provider that takes JSON
  credentials (Vertex AI, Bedrock, SageMaker, Azure).
* Evaluator calls use the provider the saved credentials belong to, and a
  saved credential whose provider can't be told is refused.
* A Bedrock API key keeps its region from create through validation and run.
* A credential value that names an environment variable or identity
  (``os.environ/...``, ``oidc/...``) is refused when saved and never sent.
"""

import json
import re
import socket
import sys
import types
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from agentic_eval.core_evals.run_prompt.litellm_models import (
    InvalidCustomModelKeyError,
    InvalidProviderKeyError,
    LiteLLMModelManager,
)
from model_hub.models.api_key import ApiKey
from model_hub.models.custom_models import CustomAIModel
from model_hub.utils.custom_model_credentials import (
    AWS_CREDENTIALS_REQUIRED,
    AZURE_CREDENTIALS_REQUIRED,
    BEDROCK_API_KEY_REQUIRED,
    DISALLOWED_CREDENTIAL_FIELDS,
    MODEL_PROVIDER_MISMATCH,
    PROVIDER_UNKNOWN,
    VERTEX_CREDENTIALS_REQUIRED,
    CustomModelCredentialError,
    check_litellm_payload_credentials,
)

API_KEYS_URL = "/model-hub/api-keys/"
CREATE_URL = "/model-hub/custom_models/create/"
EDIT_URL = "/model-hub/custom_models/edit/"
SYNTHETIC_KEY = "synthetic-key"
USER_KEY = "synthetic-user-key"
NEW_KEY = "synthetic-new-key"
REGION = "us-east-1"
BEDROCK_MODEL = "anthropic.claude-3-haiku-20240307-v1:0"
OTHER_PROVIDER_NAME = "vertex_ai/x"
AZURE_BASE = "https://synthetic.openai.azure.com"
AZURE_CONFIG = {
    "api_key": USER_KEY,
    "api_base": AZURE_BASE,
    "api_version": "2024-02-15-preview",
}
AWS_CONFIG = {
    "aws_access_key_id": "AKIAEXAMPLE",
    "aws_secret_access_key": "secret-example",
    "aws_region_name": REGION,
}
# A synthetic Vertex AI service account key; the private key is a plain
# placeholder string.
SERVICE_ACCOUNT = {
    "type": "service_account",
    "project_id": "synthetic-project",
    "private_key_id": "synthetic-private-key-id",
    "private_key": "synthetic-private-key",
    "client_email": "synthetic@synthetic-project.iam.gserviceaccount.com",
    "client_id": "000000000000000000000",
    "token_uri": "https://oauth2.googleapis.com/token",
}
PROMPT = [{"role": "user", "content": "Score this."}]


@pytest.fixture(autouse=True)
def _stub_synthetic_endpoint_dns(monkeypatch):
    real_getaddrinfo = socket.getaddrinfo

    def fake_getaddrinfo(host, port, *args, **kwargs):
        if host == "synthetic.openai.azure.com":
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0))]
        return real_getaddrinfo(host, port, *args, **kwargs)

    monkeypatch.setattr("tfc.utils.ssrf_guard.socket.getaddrinfo", fake_getaddrinfo)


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
def validate(monkeypatch):
    mock = Mock(return_value="ok")
    monkeypatch.setattr("model_hub.views.custom_model.validate_model_working", mock)
    return mock


def _api_key_url(row_id):
    return f"{API_KEYS_URL}{row_id}/"


def _saved_provider_key(
    organization, provider, *, key=None, config_json=None, workspace=None
):
    # Created through the ORM so no save-time check runs.
    return ApiKey.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        provider=provider,
        key=key,
        config_json=config_json,
    )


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


def _evaluator(monkeypatch, provider, api_key, model_name="local-model"):
    from agentic_eval.core.llm.llm import LLM

    monkeypatch.setattr(LLM, "_init_client", lambda *_: None)
    monkeypatch.setattr(LLM, "_requires_managed_transport", lambda *_: False)
    # No gateway client, so every call here goes to LiteLLM.
    gateway_module = types.ModuleType("ee.usage.services.gateway_llm_client")
    gateway_module.get_gateway_client = lambda: None
    monkeypatch.setitem(
        sys.modules, "ee.usage.services.gateway_llm_client", gateway_module
    )
    provider_call = Mock(return_value=_completion_response())
    monkeypatch.setattr("agentic_eval.core.llm.llm.litellm.completion", provider_call)
    llm = LLM(provider=provider, model_name=model_name, api_key=api_key)
    return llm, provider_call


def _custom_prompt_template(provider):
    return SimpleNamespace(
        config={
            "eval_type_id": "CustomPromptEvaluator",
            "provider": provider,
            "output": "Pass/Fail",
            "rule_prompt": "Score the answer.",
        },
        choices=None,
        choice_scores=None,
        multi_choice=False,
        organization=None,
        workspace=None,
    )


# ---------------------------------------------------------------------------
# An update that keeps the stored credential checks it for the new provider
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_provider_only_update_of_a_plain_key_to_vertex_is_refused(
    auth_client, organization
):
    created = auth_client.post(
        API_KEYS_URL, {"provider": "openai", "key": SYNTHETIC_KEY}, format="json"
    )
    assert created.status_code == 200, created.data
    row_id = created.data["result"]["id"]

    response = auth_client.patch(
        _api_key_url(row_id), {"provider": "vertex_ai"}, format="json"
    )

    assert response.status_code == 400, response.data
    assert VERTEX_CREDENTIALS_REQUIRED in str(response.data)
    row = ApiKey.no_workspace_objects.get(id=row_id)
    assert row.provider == "openai"
    assert row.actual_key == SYNTHETIC_KEY
    assert row.actual_json == {}


@pytest.mark.django_db
@pytest.mark.parametrize(
    "body",
    [{"provider": "vertex_ai"}, {"note": "x"}],
    ids=["same-provider", "ignored-field"],
)
def test_update_of_a_service_account_row_without_new_credentials_is_saved(
    auth_client, organization, workspace, body
):
    row = _saved_provider_key(
        organization,
        "vertex_ai",
        config_json=dict(SERVICE_ACCOUNT),
        workspace=workspace,
    )

    response = auth_client.patch(_api_key_url(row.id), body, format="json")

    assert response.status_code == 200, response.data
    saved = ApiKey.no_workspace_objects.get(id=row.id)
    assert saved.provider == "vertex_ai"
    assert saved.actual_json == SERVICE_ACCOUNT


@pytest.mark.django_db
@pytest.mark.parametrize("method", ["put", "patch"])
@pytest.mark.parametrize(
    "stored,message",
    [
        ({"key": SYNTHETIC_KEY}, BEDROCK_API_KEY_REQUIRED),
        (
            {
                "aws_access_key_id": "AKIAEXAMPLE",
                "aws_secret_access_key": "secret-example",
            },
            AWS_CREDENTIALS_REQUIRED,
        ),
    ],
    ids=["api-key-without-region", "access-keys-without-region"],
)
def test_provider_only_update_of_a_bedrock_row_without_region_is_refused(
    auth_client, organization, workspace, method, stored, message
):
    row = _saved_provider_key(
        organization, "bedrock", config_json=dict(stored), workspace=workspace
    )
    send = getattr(auth_client, method)

    response = send(_api_key_url(row.id), {"provider": "bedrock"}, format="json")

    assert response.status_code == 400, response.data
    assert message in str(response.data)
    saved = ApiKey.no_workspace_objects.get(id=row.id)
    assert saved.provider == "bedrock"
    assert saved.actual_json == stored


# ---------------------------------------------------------------------------
# A provider key save needs a usable credential of its provider
# ---------------------------------------------------------------------------


@pytest.mark.django_db
@pytest.mark.parametrize(
    "body,message",
    [
        (
            {"provider": "bedrock", "config_json": {"aws_region_name": REGION}},
            BEDROCK_API_KEY_REQUIRED,
        ),
        (
            {"provider": "vertex_ai", "config_json": {"project_id": "p"}},
            VERTEX_CREDENTIALS_REQUIRED,
        ),
        (
            {"provider": "openai", "key": "os.environ/OPENAI_API_KEY"},
            DISALLOWED_CREDENTIAL_FIELDS,
        ),
        (
            {
                "provider": "bedrock",
                "config_json": {
                    **AWS_CONFIG,
                    "aws_access_key_id": "os.environ/AWS_ACCESS_KEY_ID",
                },
            },
            DISALLOWED_CREDENTIAL_FIELDS,
        ),
    ],
    ids=[
        "bedrock-region-only",
        "vertex-project-only",
        "openai-env-reference",
        "bedrock-env-reference",
    ],
)
def test_provider_key_save_without_a_usable_credential_is_refused(
    auth_client, organization, body, message
):
    response = auth_client.post(API_KEYS_URL, body, format="json")

    assert response.status_code == 400, response.data
    assert message in str(response.data)
    assert not ApiKey.no_workspace_objects.filter(
        organization=organization, provider=body["provider"]
    ).exists()


@pytest.mark.django_db
def test_vertex_service_account_sent_as_json_text_is_saved(auth_client, organization):
    response = auth_client.post(
        API_KEYS_URL,
        {"provider": "vertex_ai", "config_json": json.dumps(SERVICE_ACCOUNT)},
        format="json",
    )

    assert response.status_code == 200, response.data
    row = ApiKey.no_workspace_objects.get(id=response.data["result"]["id"])
    assert row.organization_id == organization.id
    assert row.actual_json == SERVICE_ACCOUNT
    assert row.actual_key is None


# ---------------------------------------------------------------------------
# A plain string key is never a JSON provider's credential at run time
# ---------------------------------------------------------------------------


@pytest.mark.django_db
@pytest.mark.parametrize(
    "provider,message",
    [
        ("vertex_ai", VERTEX_CREDENTIALS_REQUIRED),
        ("bedrock", BEDROCK_API_KEY_REQUIRED),
        ("sagemaker", AWS_CREDENTIALS_REQUIRED),
        ("azure", AZURE_CREDENTIALS_REQUIRED),
    ],
)
def test_plain_provider_key_for_a_json_provider_is_refused(
    organization, provider, message
):
    _saved_provider_key(organization, provider, key=SYNTHETIC_KEY)
    manager = LiteLLMModelManager("synthetic-model", organization_id=organization.id)

    with pytest.raises(InvalidProviderKeyError) as raised:
        manager.get_provider_api_key(organization.id, provider)

    assert raised.value.provider == provider
    assert message in str(raised.value)


@pytest.mark.django_db
def test_plain_provider_key_for_openai_is_returned(organization):
    _saved_provider_key(organization, "openai", key=SYNTHETIC_KEY)
    manager = LiteLLMModelManager("synthetic-model", organization_id=organization.id)

    assert manager.get_provider_api_key(organization.id, "openai") == SYNTHETIC_KEY


# ---------------------------------------------------------------------------
# Evaluator credentials come with their own provider
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_eval_credentials_of_a_custom_model_come_with_its_provider(
    organization, workspace, user
):
    from evaluations.engine.instance import _get_credentials

    _saved_model(
        organization, workspace, user, "anthropic", {"api_key": USER_KEY}, "saved"
    )

    api_key, provider = _get_credentials("saved", organization.id)

    assert api_key == {"api_key": USER_KEY}
    assert provider == "anthropic"


@pytest.mark.django_db
def test_eval_credentials_of_a_provider_key_come_with_its_provider(organization):
    from evaluations.engine.instance import _get_credentials

    _saved_provider_key(organization, "openai", key=SYNTHETIC_KEY)

    api_key, provider = _get_credentials("gpt-4o", organization.id)

    assert api_key == SYNTHETIC_KEY
    assert provider == "openai"


@pytest.mark.django_db
def test_eval_config_uses_the_credentials_provider_over_the_template(
    organization, workspace, user
):
    from evaluations.engine.instance import prepare_eval_config

    _saved_model(
        organization, workspace, user, "anthropic", {"api_key": USER_KEY}, "saved"
    )

    config, _ = prepare_eval_config(
        _custom_prompt_template("openai"),
        {},
        model="saved",
        organization_id=organization.id,
    )

    assert config["provider"] == "anthropic"
    assert config["api_key"] == {"api_key": USER_KEY}
    assert config["model"] == "saved"


@pytest.mark.django_db
def test_evaluator_dict_credential_without_a_provider_is_refused(monkeypatch):
    llm, provider_call = _evaluator(monkeypatch, "", {"api_key": SYNTHETIC_KEY})

    with pytest.raises(ValueError, match=_matches(PROVIDER_UNKNOWN)):
        llm.call_llm(PROMPT, "")

    provider_call.assert_not_called()


@pytest.mark.django_db
def test_evaluator_azure_call_drops_a_token_reference(monkeypatch):
    llm, provider_call = _evaluator(
        monkeypatch,
        "azure",
        {**AZURE_CONFIG, "azure_ad_token": "oidc/x"},
        "local-deployment",
    )

    assert llm.call_llm(PROMPT, "azure") == "ok"

    kwargs = provider_call.call_args.kwargs
    assert "azure_ad_token" not in kwargs
    assert kwargs["api_key"] == USER_KEY
    assert kwargs["api_base"] == AZURE_BASE


@pytest.mark.django_db
def test_evaluator_azure_call_sends_a_literal_token(monkeypatch):
    llm, provider_call = _evaluator(
        monkeypatch,
        "azure",
        {**AZURE_CONFIG, "azure_ad_token": "synthetic-ad-token"},
        "local-deployment",
    )

    assert llm.call_llm(PROMPT, "azure") == "ok"

    kwargs = provider_call.call_args.kwargs
    assert kwargs["azure_ad_token"] == "synthetic-ad-token"
    assert kwargs["api_key"] == USER_KEY


# ---------------------------------------------------------------------------
# A Bedrock API key keeps its region
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_legacy_run_prompt_bedrock_api_key_reaches_the_payload_with_its_region(
    monkeypatch,
):
    # Legacy path only: _litellm_response_old runs only while the new run
    # prompt handlers are switched off. The handler path builds its payload
    # through PayloadBuilder._add_api_key, covered in
    # test_saved_credential_save_paths.py.
    from agentic_eval.core_evals.run_prompt.litellm_response import RunPrompt

    saved = {"key": SYNTHETIC_KEY, "aws_region_name": REGION}
    monkeypatch.setattr(
        LiteLLMModelManager, "get_provider", lambda *_args, **_kwargs: "bedrock"
    )
    monkeypatch.setattr(
        LiteLLMModelManager, "get_api_key", lambda *_args, **_kwargs: dict(saved)
    )
    sent = []

    def regular_response(_self, payload, _start_time):
        sent.append(payload)
        return "ok", {}

    monkeypatch.setattr(RunPrompt, "_regular_response", regular_response)
    prompt = RunPrompt(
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

    assert prompt._litellm_response_old() == ("ok", {})

    assert prompt.api_key == {"api_key": SYNTHETIC_KEY, "aws_region_name": REGION}
    assert len(sent) == 1
    payload = sent[0]
    assert payload["api_key"] == SYNTHETIC_KEY
    assert payload["aws_region_name"] == REGION
    assert payload["custom_llm_provider"] == "bedrock"
    assert "key" not in payload


@pytest.mark.django_db
def test_create_bedrock_api_key_with_region_is_saved_with_both(
    auth_client, organization, completion
):
    config_json = {"key": SYNTHETIC_KEY, "aws_region_name": REGION}

    response = auth_client.post(
        CREATE_URL, _create_body("bedrock", config_json, BEDROCK_MODEL), format="json"
    )

    assert response.status_code == 200, response.data
    completion.assert_called_once()
    kwargs = completion.call_args.kwargs
    assert kwargs["api_key"] == SYNTHETIC_KEY
    assert kwargs["aws_region_name"] == REGION
    assert kwargs["custom_llm_provider"] == "bedrock"
    saved = CustomAIModel.no_workspace_objects.get(
        organization=organization, user_model_id=BEDROCK_MODEL
    )
    assert saved.provider == "bedrock"
    assert saved.actual_json == config_json


def test_validation_of_a_bedrock_api_key_sends_its_region(monkeypatch):
    from model_hub.utils.utils import validate_model_working

    provider_call = Mock(return_value=_completion_response())
    monkeypatch.setattr("model_hub.utils.utils.litellm.completion", provider_call)

    result = validate_model_working(
        BEDROCK_MODEL, {"api_key": "k", "aws_region_name": REGION}, "bedrock"
    )

    # The saved-key path returns None once the provider call succeeds.
    assert result is None
    provider_call.assert_called_once()
    kwargs = provider_call.call_args.kwargs
    assert kwargs["api_key"] == "k"
    assert kwargs["aws_region_name"] == REGION
    assert kwargs["custom_llm_provider"] == "bedrock"


# ---------------------------------------------------------------------------
# An edit with new credentials keeps the model name on their provider
# ---------------------------------------------------------------------------


@pytest.mark.django_db
@pytest.mark.parametrize(
    "provider,saved_config,new_config",
    [
        ("anthropic", {"api_key": USER_KEY}, {"api_key": NEW_KEY}),
        ("azure", dict(AZURE_CONFIG), {**AZURE_CONFIG, "api_key": NEW_KEY}),
    ],
    ids=["anthropic", "azure"],
)
def test_edit_with_new_credentials_and_another_providers_name_is_refused(
    auth_client,
    organization,
    workspace,
    user,
    completion,
    validate,
    provider,
    saved_config,
    new_config,
):
    model = _saved_model(
        organization, workspace, user, provider, dict(saved_config), "local-model"
    )

    response = auth_client.patch(
        EDIT_URL,
        {
            "id": str(model.id),
            "config_json": new_config,
            "model_name": OTHER_PROVIDER_NAME,
        },
        format="json",
    )

    assert response.status_code == 400, response.data
    assert MODEL_PROVIDER_MISMATCH in str(response.data)
    saved = CustomAIModel.objects.get(id=model.id)
    assert saved.user_model_id == "local-model"
    assert saved.actual_json == saved_config
    validate.assert_not_called()
    completion.assert_not_called()


# ---------------------------------------------------------------------------
# A credential value that names an environment variable is refused
# ---------------------------------------------------------------------------


@pytest.mark.django_db
@pytest.mark.parametrize(
    "config_json",
    [
        {"key": "os.environ/OPENAI_API_KEY"},
        {"key": USER_KEY, "api_base": "os.environ/OPENAI_API_BASE"},
    ],
    ids=["key", "api-base"],
)
def test_create_with_an_env_reference_is_refused(
    auth_client, organization, completion, validate, config_json
):
    response = auth_client.post(
        CREATE_URL, _create_body("openai", config_json), format="json"
    )

    assert response.status_code == 400, response.data
    assert DISALLOWED_CREDENTIAL_FIELDS in str(response.data)
    validate.assert_not_called()
    completion.assert_not_called()
    assert not CustomAIModel.no_workspace_objects.filter(
        organization=organization, user_model_id="local-llama"
    ).exists()


@pytest.mark.django_db
def test_edit_with_an_env_reference_is_refused(
    auth_client, organization, workspace, user, completion, validate
):
    model = _saved_model(
        organization, workspace, user, "openai", {"key": USER_KEY}, "local-llama"
    )

    response = auth_client.patch(
        EDIT_URL,
        {"id": str(model.id), "config_json": {"key": "os.environ/OPENAI_API_KEY"}},
        format="json",
    )

    assert response.status_code == 400, response.data
    assert DISALLOWED_CREDENTIAL_FIELDS in str(response.data)
    assert CustomAIModel.objects.get(id=model.id).actual_json == {"key": USER_KEY}
    validate.assert_not_called()
    completion.assert_not_called()


@pytest.mark.parametrize(
    "payload,provider",
    [
        ({"api_key": "os.environ/X"}, "openai"),
        (
            {"api_key": USER_KEY, "api_base": AZURE_BASE, "azure_ad_token": "oidc/x"},
            "azure",
        ),
        (
            {
                **AWS_CONFIG,
                "aws_secret_access_key": "os.environ/AWS_SECRET_ACCESS_KEY",
            },
            "bedrock",
        ),
    ],
    ids=["api-key", "azure-ad-token", "aws-secret"],
)
def test_payload_with_an_env_reference_is_refused(payload, provider):
    with pytest.raises(
        CustomModelCredentialError, match=_matches(DISALLOWED_CREDENTIAL_FIELDS)
    ):
        check_litellm_payload_credentials(payload, provider)


# ---------------------------------------------------------------------------
# Saved credentials with no provider are refused at every evaluator lookup
# ---------------------------------------------------------------------------


def _saved_model_without_provider(organization, workspace, user):
    model = _saved_model(
        organization, workspace, user, "openai", {"api_key": USER_KEY}, "saved"
    )
    # save() refuses a blank provider, so the stored row is changed in place.
    CustomAIModel.objects.filter(id=model.id).update(provider="")
    return model


def _engine_credentials(model, organization_id):
    from evaluations.engine.instance import _get_credentials

    return _get_credentials(model, organization_id)


def _runner_api_key(model, organization_id):
    from model_hub.views.eval_runner import EvaluationRunner

    runner = EvaluationRunner.__new__(EvaluationRunner)
    return runner._get_api_key(model, organization_id)


@pytest.mark.django_db
def test_eval_credentials_of_a_custom_model_without_a_provider_are_refused(
    organization, workspace, user
):
    from evaluations.engine.instance import _get_credentials

    _saved_model_without_provider(organization, workspace, user)

    with pytest.raises(
        InvalidCustomModelKeyError, match=_matches(PROVIDER_UNKNOWN)
    ) as raised:
        _get_credentials("saved", organization.id)

    assert raised.value.provider == ""


@pytest.mark.django_db
def test_eval_config_of_a_custom_model_without_a_provider_is_refused(
    organization, workspace, user, monkeypatch
):
    from evaluations.engine import instance

    _saved_model_without_provider(organization, workspace, user)
    provider_lookup = Mock(return_value="openai")
    monkeypatch.setattr(
        "model_hub.utils.llm_providers.get_provider_for_model", provider_lookup
    )

    with pytest.raises(InvalidCustomModelKeyError, match=_matches(PROVIDER_UNKNOWN)):
        instance.prepare_eval_config(
            _custom_prompt_template("openai"),
            {},
            model="saved",
            organization_id=organization.id,
        )

    provider_lookup.assert_not_called()


def test_eval_config_never_falls_back_to_the_template_provider(monkeypatch):
    from evaluations.engine import instance

    monkeypatch.setattr(
        instance,
        "_get_credentials_and_model",
        Mock(return_value=("k", "", "local-model")),
    )
    provider_lookup = Mock(return_value="openai")
    monkeypatch.setattr(
        "model_hub.utils.llm_providers.get_provider_for_model", provider_lookup
    )

    config, _ = instance.prepare_eval_config(
        _custom_prompt_template("openai"),
        {},
        model="local-model",
        organization_id="synthetic-org",
    )

    assert config["provider"] != "openai"
    provider_lookup.assert_not_called()


@pytest.mark.django_db
def test_eval_runner_key_of_a_custom_model_without_a_provider_is_refused(
    organization, workspace, user
):
    from model_hub.views.eval_runner import EvaluationRunner

    _saved_model_without_provider(organization, workspace, user)
    runner = EvaluationRunner.__new__(EvaluationRunner)

    with pytest.raises(InvalidCustomModelKeyError, match=_matches(PROVIDER_UNKNOWN)):
        runner._get_api_key("saved", organization.id)

    assert getattr(runner, "_credential_provider", None) is None


@pytest.mark.django_db
@pytest.mark.parametrize(
    "lookup", [_engine_credentials, _runner_api_key], ids=["engine", "eval-runner"]
)
def test_key_lookup_that_records_no_credentials_provider_is_refused(
    monkeypatch, lookup, organization
):
    # A key comes back, but the manager never records whose it is.
    monkeypatch.setattr(
        LiteLLMModelManager, "get_api_key", lambda *_args, **_kwargs: SYNTHETIC_KEY
    )

    with pytest.raises(InvalidCustomModelKeyError, match=_matches(PROVIDER_UNKNOWN)):
        lookup("local-model", organization.id)
