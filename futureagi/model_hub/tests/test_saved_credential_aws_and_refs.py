"""AWS role settings, environment references and partial AWS credentials.

* An AWS role, session name or external ID is refused when a custom model or
  provider key is saved, and in the last payload check even next to access
  keys. The copy helpers never pass them on.
* A value that names an environment variable or identity (``os.environ/...``
  or ``oidc/...``) is refused when saved in any field, and in the payload
  check for every credential and endpoint field.
* An AWS access key without its secret or region is refused before any
  provider call, on the payload builder, evaluator and validation paths.
* A new provider key needs a credential of its own.
* A Bedrock model saved with both a key and full AWS fields is validated with
  the key and its region, which LiteLLM sends ahead of the AWS keys.
* When the saved credentials belong to another provider than the eval
  template names, the credentials' provider is used and a warning is logged.
"""

import re
import sys
import types
from types import SimpleNamespace
from unittest.mock import Mock, call

import litellm
import pytest

from agentic_eval.core_evals.run_prompt.runprompt_handlers.utils import payload_builder
from model_hub.models.api_key import ApiKey
from model_hub.models.custom_models import CustomAIModel
from model_hub.utils.custom_model_credentials import (
    API_KEY_REQUIRED,
    AWS_CREDENTIALS_REQUIRED,
    BEDROCK_API_KEY_REQUIRED,
    DISALLOWED_CREDENTIAL_FIELDS,
    CustomModelCredentialError,
    aws_credential_kwargs,
    check_litellm_payload_credentials,
    custom_model_credential_error,
    disallowed_credential_fields,
)

API_KEYS_URL = "/model-hub/api-keys/"
CREATE_URL = "/model-hub/custom_models/create/"
EDIT_URL = "/model-hub/custom_models/edit/"
SYNTHETIC_KEY = "synthetic-key"
USER_KEY = "synthetic-user-key"
REGION = "us-east-1"
BEDROCK_MODEL = "anthropic.claude-3-haiku-20240307-v1:0"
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
ROLE_FIELDS = {
    "aws_role_name": "synthetic-role",
    "aws_session_name": "synthetic-session",
    "aws_external_id": "synthetic-external-id",
}
PARTIAL_AWS = [
    {"aws_access_key_id": "AKIAEXAMPLE", "aws_region_name": REGION},
    {"aws_access_key_id": "AKIAEXAMPLE", "aws_secret_access_key": "secret-example"},
]
PARTIAL_AWS_IDS = ["without-secret", "without-region"]
REFERENCE_FIELDS = [
    "api_key",
    "api_base",
    "api_version",
    "azure_ad_token",
    "azure_endpoint",
    "aws_access_key_id",
    "aws_secret_access_key",
    "aws_region_name",
    "aws_session_token",
]
PROMPT = [{"role": "user", "content": "Score this."}]
OVERRIDE_EVENT = "eval_provider_overridden_by_credentials"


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


def _override_warnings(logger):
    return [
        logged
        for logged in logger.warning.call_args_list
        if logged.args[:1] == (OVERRIDE_EVENT,)
    ]


# ---------------------------------------------------------------------------
# AWS role settings are refused when saved and in the payload check
# ---------------------------------------------------------------------------


@pytest.mark.django_db
@pytest.mark.parametrize("field", list(ROLE_FIELDS))
def test_custom_model_create_with_an_aws_role_setting_is_refused(
    auth_client, organization, completion, validate, field
):
    config_json = {**AWS_CONFIG, field: ROLE_FIELDS[field]}

    response = auth_client.post(
        CREATE_URL, _create_body("bedrock", config_json, BEDROCK_MODEL), format="json"
    )

    assert response.status_code == 400, response.data
    assert DISALLOWED_CREDENTIAL_FIELDS in str(response.data)
    validate.assert_not_called()
    completion.assert_not_called()
    assert not CustomAIModel.no_workspace_objects.filter(
        organization=organization, user_model_id=BEDROCK_MODEL
    ).exists()


@pytest.mark.django_db
@pytest.mark.parametrize("field", list(ROLE_FIELDS))
def test_custom_model_edit_with_an_aws_role_setting_is_refused(
    auth_client, organization, workspace, user, completion, validate, field
):
    model = _saved_model(
        organization, workspace, user, "bedrock", dict(AWS_CONFIG), BEDROCK_MODEL
    )

    response = auth_client.patch(
        EDIT_URL,
        {
            "id": str(model.id),
            "config_json": {**AWS_CONFIG, field: ROLE_FIELDS[field]},
        },
        format="json",
    )

    assert response.status_code == 400, response.data
    assert DISALLOWED_CREDENTIAL_FIELDS in str(response.data)
    assert CustomAIModel.objects.get(id=model.id).actual_json == AWS_CONFIG
    validate.assert_not_called()
    completion.assert_not_called()


@pytest.mark.django_db
@pytest.mark.parametrize("field", list(ROLE_FIELDS))
def test_provider_key_save_with_an_aws_role_setting_is_refused(
    auth_client, organization, field
):
    response = auth_client.post(
        API_KEYS_URL,
        {
            "provider": "bedrock",
            "config_json": {**AWS_CONFIG, field: ROLE_FIELDS[field]},
        },
        format="json",
    )

    assert response.status_code == 400, response.data
    assert DISALLOWED_CREDENTIAL_FIELDS in str(response.data)
    assert not ApiKey.no_workspace_objects.filter(
        organization=organization, provider="bedrock"
    ).exists()


@pytest.mark.parametrize("provider", ["bedrock", "sagemaker"])
@pytest.mark.parametrize("field", list(ROLE_FIELDS))
def test_payload_with_an_aws_role_setting_next_to_access_keys_is_refused(
    provider, field
):
    payload = {
        "model": BEDROCK_MODEL,
        "custom_llm_provider": provider,
        **AWS_CONFIG,
        field: ROLE_FIELDS[field],
    }

    with pytest.raises(
        CustomModelCredentialError, match=_matches(DISALLOWED_CREDENTIAL_FIELDS)
    ):
        check_litellm_payload_credentials(payload, provider, org_credential=True)


@pytest.mark.parametrize("provider", ["bedrock", "sagemaker"])
def test_aws_credential_kwargs_never_copy_role_settings(provider):
    saved = {**AWS_CONFIG, "aws_session_token": "synthetic-token", **ROLE_FIELDS}

    kwargs = aws_credential_kwargs(saved, provider)

    assert kwargs == {**AWS_CONFIG, "aws_session_token": "synthetic-token"}


@pytest.mark.parametrize("provider", ["bedrock", "sagemaker"])
def test_payload_builder_drops_role_settings_from_a_saved_aws_row(provider):
    payload = _add_api_key(provider, {**AWS_CONFIG, **ROLE_FIELDS}, model=BEDROCK_MODEL)

    assert payload["custom_llm_provider"] == provider
    for field, value in AWS_CONFIG.items():
        assert payload[field] == value
    for field in ROLE_FIELDS:
        assert field not in payload


@pytest.mark.django_db
def test_evaluator_drops_role_settings_from_a_saved_aws_row(monkeypatch):
    llm, provider_call = _evaluator(
        monkeypatch, "bedrock", {**AWS_CONFIG, **ROLE_FIELDS}, BEDROCK_MODEL
    )

    assert llm.call_llm(PROMPT, "bedrock") == "ok"

    kwargs = provider_call.call_args.kwargs
    assert kwargs["custom_llm_provider"] == "bedrock"
    assert kwargs["aws_access_key_id"] == AWS_CONFIG["aws_access_key_id"]
    for field in ROLE_FIELDS:
        assert field not in kwargs


# ---------------------------------------------------------------------------
# Environment and identity references are refused when saved and sent
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("prefix", ["os.environ/", "oidc/"])
@pytest.mark.parametrize("field", REFERENCE_FIELDS)
def test_disallowed_fields_list_a_reference_in_any_field(field, prefix):
    reference = f"{prefix}SYNTHETIC_NAME"

    assert disallowed_credential_fields({field: reference}) == [field]
    assert disallowed_credential_fields({"config_json": {field: reference}}) == [field]
    assert disallowed_credential_fields({"note": reference}) == ["note"]


@pytest.mark.django_db
@pytest.mark.parametrize(
    "provider,config_json",
    [
        ("azure", {**AZURE_CONFIG, "api_key": "os.environ/AZURE_API_KEY"}),
        ("azure", {**AZURE_CONFIG, "api_base": "oidc/synthetic-audience"}),
        ("azure", {**AZURE_CONFIG, "api_version": "os.environ/AZURE_API_VERSION"}),
        ("azure", {**AZURE_CONFIG, "azure_ad_token": "oidc/synthetic-audience"}),
        ("azure", {**AZURE_CONFIG, "azure_endpoint": "os.environ/AZURE_ENDPOINT"}),
        (
            "bedrock",
            {**AWS_CONFIG, "aws_access_key_id": "oidc/synthetic-audience"},
        ),
        (
            "bedrock",
            {**AWS_CONFIG, "aws_secret_access_key": "os.environ/AWS_SECRET"},
        ),
        ("bedrock", {**AWS_CONFIG, "aws_region_name": "os.environ/AWS_REGION"}),
        (
            "sagemaker",
            {**AWS_CONFIG, "aws_session_token": "os.environ/AWS_SESSION_TOKEN"},
        ),
    ],
    ids=[
        "api-key",
        "api-base",
        "api-version",
        "azure-ad-token",
        "azure-endpoint",
        "aws-access-key-id",
        "aws-secret-access-key",
        "aws-region-name",
        "aws-session-token",
    ],
)
def test_provider_key_save_with_a_reference_is_refused(
    auth_client, organization, provider, config_json
):
    response = auth_client.post(
        API_KEYS_URL,
        {"provider": provider, "config_json": config_json},
        format="json",
    )

    assert response.status_code == 400, response.data
    assert DISALLOWED_CREDENTIAL_FIELDS in str(response.data)
    assert not ApiKey.no_workspace_objects.filter(
        organization=organization, provider=provider
    ).exists()


@pytest.mark.django_db
@pytest.mark.parametrize(
    "provider,config_json,model_name",
    [
        (
            "azure",
            {**AZURE_CONFIG, "azure_ad_token": "oidc/synthetic-audience"},
            "local-deployment",
        ),
        (
            "azure",
            {**AZURE_CONFIG, "azure_endpoint": "os.environ/AZURE_ENDPOINT"},
            "local-deployment",
        ),
        (
            "bedrock",
            {**AWS_CONFIG, "aws_region_name": "os.environ/AWS_REGION"},
            BEDROCK_MODEL,
        ),
        (
            "bedrock",
            {**AWS_CONFIG, "aws_session_token": "oidc/synthetic-audience"},
            BEDROCK_MODEL,
        ),
    ],
    ids=[
        "azure-ad-token",
        "azure-endpoint",
        "aws-region-name",
        "aws-session-token",
    ],
)
def test_custom_model_create_with_a_reference_is_refused(
    auth_client, organization, completion, validate, provider, config_json, model_name
):
    response = auth_client.post(
        CREATE_URL, _create_body(provider, config_json, model_name), format="json"
    )

    assert response.status_code == 400, response.data
    assert DISALLOWED_CREDENTIAL_FIELDS in str(response.data)
    validate.assert_not_called()
    completion.assert_not_called()
    assert not CustomAIModel.no_workspace_objects.filter(
        organization=organization, user_model_id=model_name
    ).exists()


@pytest.mark.parametrize("org_credential", [False, True])
@pytest.mark.parametrize(
    "payload,provider",
    [
        ({"model": "gpt-4o", "api_key": "oidc/synthetic-audience"}, "openai"),
        (
            {
                "model": "gpt-4o",
                "api_key": USER_KEY,
                "api_base": "os.environ/OPENAI_API_BASE",
            },
            "openai",
        ),
        (
            {**AZURE_CONFIG, "api_version": "os.environ/AZURE_API_VERSION"},
            "azure",
        ),
        (
            {**AZURE_CONFIG, "azure_ad_token": "oidc/synthetic-audience"},
            "azure",
        ),
        (
            {**AZURE_CONFIG, "azure_endpoint": "os.environ/AZURE_ENDPOINT"},
            "azure",
        ),
        (
            {**AWS_CONFIG, "aws_access_key_id": "os.environ/AWS_ACCESS_KEY_ID"},
            "bedrock",
        ),
        (
            {**AWS_CONFIG, "aws_secret_access_key": "oidc/synthetic-audience"},
            "bedrock",
        ),
        (
            {**AWS_CONFIG, "aws_region_name": "os.environ/AWS_REGION"},
            "sagemaker",
        ),
        (
            {**AWS_CONFIG, "aws_session_token": "os.environ/AWS_SESSION_TOKEN"},
            "bedrock",
        ),
    ],
    ids=[
        "api-key",
        "api-base",
        "api-version",
        "azure-ad-token",
        "azure-endpoint",
        "aws-access-key-id",
        "aws-secret-access-key",
        "aws-region-name",
        "aws-session-token",
    ],
)
def test_payload_with_a_reference_in_a_credential_field_is_refused(
    payload, provider, org_credential
):
    with pytest.raises(
        CustomModelCredentialError, match=_matches(DISALLOWED_CREDENTIAL_FIELDS)
    ):
        check_litellm_payload_credentials(
            dict(payload), provider, org_credential=org_credential
        )


# ---------------------------------------------------------------------------
# A partial AWS credential never reaches the provider
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("provider", ["bedrock", "sagemaker"])
@pytest.mark.parametrize("saved", PARTIAL_AWS, ids=PARTIAL_AWS_IDS)
def test_payload_builder_refuses_a_partial_aws_credential(monkeypatch, provider, saved):
    provider_call = Mock(return_value=_completion_response())
    monkeypatch.setattr(litellm, "completion", provider_call)

    with pytest.raises(
        CustomModelCredentialError, match=_matches(AWS_CREDENTIALS_REQUIRED)
    ):
        _add_api_key(provider, dict(saved), model=BEDROCK_MODEL)

    provider_call.assert_not_called()


@pytest.mark.django_db
@pytest.mark.parametrize("provider", ["bedrock", "sagemaker"])
@pytest.mark.parametrize("saved", PARTIAL_AWS, ids=PARTIAL_AWS_IDS)
def test_evaluator_refuses_a_partial_aws_credential(monkeypatch, provider, saved):
    llm, provider_call = _evaluator(monkeypatch, provider, dict(saved))

    with pytest.raises(ValueError, match=_matches(AWS_CREDENTIALS_REQUIRED)):
        llm.call_llm(PROMPT, provider)

    provider_call.assert_not_called()


@pytest.mark.parametrize("provider", ["bedrock", "sagemaker"])
@pytest.mark.parametrize("saved", PARTIAL_AWS, ids=PARTIAL_AWS_IDS)
def test_validation_refuses_a_partial_aws_credential(monkeypatch, provider, saved):
    from model_hub.utils.utils import validate_model_working

    provider_call = Mock(return_value=_completion_response())
    monkeypatch.setattr(litellm, "completion", provider_call)

    result = validate_model_working(BEDROCK_MODEL, dict(saved), provider)

    assert isinstance(result, Exception)
    assert str(result) == AWS_CREDENTIALS_REQUIRED
    provider_call.assert_not_called()


# ---------------------------------------------------------------------------
# A new provider key needs a credential of its own
# ---------------------------------------------------------------------------


@pytest.mark.django_db
@pytest.mark.parametrize(
    "body",
    [{"provider": "openai"}, {"provider": "openai", "key": "   "}],
    ids=["no-key", "blank-key"],
)
def test_openai_provider_key_without_a_key_is_refused(auth_client, organization, body):
    response = auth_client.post(API_KEYS_URL, body, format="json")

    assert response.status_code == 400, response.data
    assert API_KEY_REQUIRED in str(response.data)
    assert not ApiKey.no_workspace_objects.filter(
        organization=organization, provider="openai"
    ).exists()


@pytest.mark.django_db
def test_bedrock_provider_key_without_any_credential_is_refused(
    auth_client, organization
):
    expected = custom_model_credential_error("bedrock", {})

    response = auth_client.post(API_KEYS_URL, {"provider": "bedrock"}, format="json")

    assert expected == BEDROCK_API_KEY_REQUIRED
    assert response.status_code == 400, response.data
    assert expected in str(response.data)
    assert not ApiKey.no_workspace_objects.filter(
        organization=organization, provider="bedrock"
    ).exists()


# ---------------------------------------------------------------------------
# A Bedrock model with a key and full AWS fields is validated with the key
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_create_bedrock_with_a_key_and_aws_fields_validates_with_the_key(
    auth_client, organization, completion
):
    config_json = {"key": SYNTHETIC_KEY, **AWS_CONFIG}

    response = auth_client.post(
        CREATE_URL, _create_body("bedrock", config_json, BEDROCK_MODEL), format="json"
    )

    assert response.status_code == 200, response.data
    completion.assert_called_once()
    kwargs = completion.call_args.kwargs
    assert kwargs["custom_llm_provider"] == "bedrock"
    assert kwargs["api_key"] == SYNTHETIC_KEY
    assert kwargs["aws_region_name"] == REGION
    assert "aws_access_key_id" not in kwargs
    assert "aws_secret_access_key" not in kwargs
    saved = CustomAIModel.no_workspace_objects.get(
        organization=organization, user_model_id=BEDROCK_MODEL
    )
    assert saved.provider == "bedrock"
    assert saved.actual_json == config_json


# ---------------------------------------------------------------------------
# The credentials' provider replaces the template's, with a warning
# ---------------------------------------------------------------------------


def test_eval_config_logs_when_the_credentials_provider_replaces_the_template(
    monkeypatch,
):
    from evaluations.engine import instance

    get_credentials = Mock(return_value=("k", "anthropic", "local-model"))
    monkeypatch.setattr(instance, "_get_credentials_and_model", get_credentials)
    logger = Mock()
    monkeypatch.setattr(instance, "logger", logger)

    config, _ = instance.prepare_eval_config(
        _custom_prompt_template("openai"),
        {},
        model="local-model",
        organization_id="synthetic-org",
    )

    assert config["provider"] == "anthropic"
    assert config["api_key"] == "k"
    get_credentials.assert_called_once_with("local-model", "synthetic-org", None)
    assert _override_warnings(logger) == [
        call(
            OVERRIDE_EVENT,
            template_provider="openai",
            credential_provider="anthropic",
        ),
    ]


@pytest.mark.parametrize(
    "template_provider", ["anthropic", None], ids=["same-provider", "no-provider"]
)
def test_eval_config_without_a_provider_change_logs_no_warning(
    monkeypatch, template_provider
):
    from evaluations.engine import instance

    monkeypatch.setattr(
        instance,
        "_get_credentials_and_model",
        Mock(return_value=("k", "anthropic", "local-model")),
    )
    logger = Mock()
    monkeypatch.setattr(instance, "logger", logger)

    config, _ = instance.prepare_eval_config(
        _custom_prompt_template(template_provider),
        {},
        model="local-model",
        organization_id="synthetic-org",
    )

    assert config["provider"] == "anthropic"
    assert _override_warnings(logger) == []


def test_eval_runner_logs_when_the_credentials_provider_replaces_the_template(
    monkeypatch,
):
    from model_hub.views import eval_runner

    logger = Mock()
    monkeypatch.setattr(eval_runner, "logger", logger)

    eval_runner._log_provider_override("openai", "anthropic")

    logger.warning.assert_called_once_with(
        OVERRIDE_EVENT,
        template_provider="openai",
        credential_provider="anthropic",
    )


@pytest.mark.parametrize(
    "template_provider",
    ["anthropic", None, ""],
    ids=["same-provider", "no-provider", "empty-provider"],
)
def test_eval_runner_without_a_provider_change_logs_no_warning(
    monkeypatch, template_provider
):
    from model_hub.views import eval_runner

    logger = Mock()
    monkeypatch.setattr(eval_runner, "logger", logger)

    eval_runner._log_provider_override(template_provider, "anthropic")

    logger.warning.assert_not_called()
