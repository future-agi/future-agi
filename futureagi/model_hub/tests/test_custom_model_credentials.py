"""Custom models always run on their own saved credentials.

LiteLLM fills a blank or missing credential from the process environment, so a
custom model whose key is empty, whitespace, missing or not a string is refused
at create, edit and run time before any provider call is made.
"""

import socket
from types import SimpleNamespace
from unittest.mock import Mock

import litellm
import pytest

from agentic_eval.core_evals.run_prompt.litellm_models import (
    InvalidCustomModelKeyError,
    LiteLLMModelManager,
    MissingProviderKeyError,
    missing_provider_key_message,
    provider_key_error_message,
)
from agentic_eval.core_evals.run_prompt.runprompt_handlers import ModelHandlerContext
from agentic_eval.core_evals.run_prompt.runprompt_handlers.handlers import ImageHandler
from agentic_eval.core_evals.run_prompt.runprompt_handlers.utils import payload_builder
from model_hub.models.custom_models import CustomAIModel
from model_hub.models.develop_dataset import Dataset, Row
from model_hub.utils.custom_model_credentials import (
    API_KEY_REQUIRED,
    AWS_CREDENTIALS_REQUIRED,
    AZURE_CREDENTIALS_REQUIRED,
    BEDROCK_API_KEY_REQUIRED,
    VERTEX_CREDENTIALS_REQUIRED,
    CustomModelCredentialError,
    check_litellm_payload_credentials,
    custom_model_credential_error,
)

CREATE_URL = "/model-hub/custom_models/create/"
EDIT_URL = "/model-hub/custom_models/edit/"
PREVIEW_URL = "/model-hub/develops/preview_run_prompt_column/"
API_BASE = "https://llm.example.test/v1"
USER_KEY = "synthetic-user-key"
AZURE_BASE = "https://synthetic.openai.azure.com"
AWS_CONFIG = {
    "aws_access_key_id": "AKIAEXAMPLE",
    "aws_secret_access_key": "secret-example",
    "aws_region_name": "us-east-1",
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


def _completion_response():
    return SimpleNamespace(
        choices=[
            SimpleNamespace(message=SimpleNamespace(content="ok"), finish_reason="stop")
        ],
        usage=SimpleNamespace(total_tokens=2, prompt_tokens=1, completion_tokens=1),
    )


@pytest.fixture(autouse=True)
def _stub_synthetic_endpoint_dns(monkeypatch):
    real_getaddrinfo = socket.getaddrinfo
    synthetic_hosts = {"llm.example.test", "synthetic.openai.azure.com"}

    def fake_getaddrinfo(host, port, *args, **kwargs):
        if isinstance(host, str) and host in synthetic_hosts:
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0))]
        return real_getaddrinfo(host, port, *args, **kwargs)

    monkeypatch.setattr("tfc.utils.ssrf_guard.socket.getaddrinfo", fake_getaddrinfo)


@pytest.fixture
def completion(monkeypatch):
    mock = Mock(return_value=_completion_response())
    monkeypatch.setattr("model_hub.utils.utils.litellm.completion", mock)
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


# ---------------------------------------------------------------------------
# The shared check
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "provider,config,expected",
    [
        ("openai", {"key": "", "api_base": API_BASE}, API_KEY_REQUIRED),
        ("openai", {"key": "   ", "api_base": API_BASE}, API_KEY_REQUIRED),
        ("openai", {"key": None, "api_base": API_BASE}, API_KEY_REQUIRED),
        ("openai", {"key": 123, "api_base": API_BASE}, API_KEY_REQUIRED),
        ("openai", {"api_base": API_BASE}, API_KEY_REQUIRED),
        ("openai", {"api_key": "", "api_base": API_BASE}, API_KEY_REQUIRED),
        ("openai", {}, API_KEY_REQUIRED),
        ("anthropic", {"api_key": " \t"}, API_KEY_REQUIRED),
        ("anthropic", {}, API_KEY_REQUIRED),
        ("azure", {"api_base": AZURE_BASE, "api_key": ""}, AZURE_CREDENTIALS_REQUIRED),
        ("azure", {"api_key": USER_KEY}, AZURE_CREDENTIALS_REQUIRED),
        # A lone key has no API base, so it is not an Azure credential.
        ("azure", {"key": USER_KEY}, AZURE_CREDENTIALS_REQUIRED),
        ("azure", {}, AZURE_CREDENTIALS_REQUIRED),
        (
            "bedrock",
            {**AWS_CONFIG, "aws_secret_access_key": "  "},
            AWS_CREDENTIALS_REQUIRED,
        ),
        # A config with none of the AWS fields is read as a Bedrock API key.
        ("bedrock", {}, BEDROCK_API_KEY_REQUIRED),
        ("sagemaker", {"aws_access_key_id": "AKIAEXAMPLE"}, AWS_CREDENTIALS_REQUIRED),
        # SageMaker takes no API key, so a lone "key" is not enough.
        ("sagemaker", {"key": USER_KEY}, AWS_CREDENTIALS_REQUIRED),
        # A Bedrock API key needs its region; without one LiteLLM uses the
        # environment's region.
        ("bedrock", {"key": USER_KEY}, BEDROCK_API_KEY_REQUIRED),
        ("bedrock", {"api_key": USER_KEY}, BEDROCK_API_KEY_REQUIRED),
        (
            "bedrock",
            {"key": USER_KEY, "aws_region_name": "   "},
            BEDROCK_API_KEY_REQUIRED,
        ),
        (
            "bedrock",
            {"key": "   ", "aws_region_name": "us-east-1"},
            BEDROCK_API_KEY_REQUIRED,
        ),
        ("bedrock", {"key": "   "}, BEDROCK_API_KEY_REQUIRED),
        # Next to any other field the row must hold full AWS access keys.
        ("bedrock", {"key": USER_KEY, "api_base": API_BASE}, AWS_CREDENTIALS_REQUIRED),
        ("vertex_ai", {}, VERTEX_CREDENTIALS_REQUIRED),
        ("vertex_ai", {"location": "us-central1"}, VERTEX_CREDENTIALS_REQUIRED),
        ("vertex_ai", {"config_json": {}}, VERTEX_CREDENTIALS_REQUIRED),
        # Vertex AI runs only on a full service account key.
        (
            "vertex_ai",
            {"project_id": "synthetic", "location": "us-central1"},
            VERTEX_CREDENTIALS_REQUIRED,
        ),
        (
            "vertex_ai",
            {"config_json": {"project_id": "synthetic"}},
            VERTEX_CREDENTIALS_REQUIRED,
        ),
        (
            "vertex_ai",
            {
                "config_json": {
                    k: v for k, v in SERVICE_ACCOUNT.items() if k != "private_key"
                }
            },
            VERTEX_CREDENTIALS_REQUIRED,
        ),
        (
            "vertex_ai",
            {**SERVICE_ACCOUNT, "private_key": "   "},
            VERTEX_CREDENTIALS_REQUIRED,
        ),
        (
            "vertex_ai",
            {**SERVICE_ACCOUNT, "type": "authorized_user"},
            VERTEX_CREDENTIALS_REQUIRED,
        ),
        ("vertex_ai", {"key": USER_KEY}, VERTEX_CREDENTIALS_REQUIRED),
        ("vertex_ai", {"api_key": USER_KEY}, VERTEX_CREDENTIALS_REQUIRED),
        ("vertex_ai", {"api_base": API_BASE}, VERTEX_CREDENTIALS_REQUIRED),
        ("openai", ["not", "a", "dict"], "Model credentials must be a JSON object."),
        # Custom endpoint rows must still be a JSON object.
        ("custom", ["not", "a", "dict"], "Model credentials must be a JSON object."),
        ("custom", None, "Model credentials must be a JSON object."),
    ],
)
def test_incomplete_credentials_are_named(provider, config, expected):
    assert custom_model_credential_error(provider, config) == expected


@pytest.mark.parametrize(
    "provider,config",
    [
        ("openai", {"key": USER_KEY}),
        ("openai", {"key": USER_KEY, "api_base": API_BASE}),
        ("openai", {"api_key": USER_KEY, "api_base": API_BASE}),
        ("anthropic", {"api_key": USER_KEY}),
        ("azure", {"api_base": AZURE_BASE, "api_key": USER_KEY}),
        ("bedrock", AWS_CONFIG),
        # A Bedrock API key with its own region.
        ("bedrock", {"key": USER_KEY, "aws_region_name": "us-east-1"}),
        ("bedrock", {"api_key": USER_KEY, "aws_region_name": "us-east-1"}),
        # A key next to full AWS credentials is accepted; the key then runs.
        ("bedrock", {"key": USER_KEY, **AWS_CONFIG}),
        ("sagemaker", AWS_CONFIG),
        ("vertex_ai", dict(SERVICE_ACCOUNT)),
        ("vertex_ai", {**SERVICE_ACCOUNT, "location": "us-central1"}),
        ("vertex_ai", {"config_json": dict(SERVICE_ACCOUNT)}),
        ("vertex_ai", {"config_json": {**SERVICE_ACCOUNT, "location": "us-central1"}}),
        # Custom HTTP endpoints never go through LiteLLM.
        ("custom", {"api_base": API_BASE, "headers": {}}),
        ("custom", {}),
    ],
)
def test_complete_credentials_pass(provider, config):
    assert custom_model_credential_error(provider, config) is None


@pytest.mark.parametrize("api_key", [None, "", "   ", 7])
def test_payload_with_api_base_needs_its_own_key(api_key):
    with pytest.raises(CustomModelCredentialError, match=API_KEY_REQUIRED):
        check_litellm_payload_credentials(
            {"api_base": API_BASE, "api_key": api_key}, "openai"
        )


def test_payload_with_its_own_credentials_is_left_alone():
    check_litellm_payload_credentials({"model": "gpt-4o"}, "openai")
    check_litellm_payload_credentials(
        {"api_base": API_BASE, "api_key": USER_KEY}, "openai"
    )
    # AWS providers sign with their own access keys, which count as the key.
    check_litellm_payload_credentials({"api_base": API_BASE, **AWS_CONFIG}, "bedrock")
    check_litellm_payload_credentials({"api_base": API_BASE, **AWS_CONFIG}, "sagemaker")


def test_payload_with_api_base_and_only_aws_keys_needs_a_key_off_aws():
    # AWS access keys are not an API key for any other provider.
    with pytest.raises(CustomModelCredentialError, match=API_KEY_REQUIRED):
        check_litellm_payload_credentials(
            {"api_base": API_BASE, **AWS_CONFIG}, "openai"
        )


# ---------------------------------------------------------------------------
# Create
# ---------------------------------------------------------------------------


@pytest.mark.django_db
@pytest.mark.parametrize(
    "config_json",
    [
        {"key": "", "api_base": API_BASE},
        {"key": "   ", "api_base": API_BASE},
        {"key": 42, "api_base": API_BASE},
        {"api_base": API_BASE},
    ],
    ids=["empty", "whitespace", "not-a-string", "missing"],
)
def test_create_openai_without_usable_key_is_refused(
    auth_client, organization, completion, config_json
):
    response = auth_client.post(
        CREATE_URL, _create_body("openai", config_json), format="json"
    )

    assert response.status_code == 400, response.data
    assert API_KEY_REQUIRED in str(response.data)
    completion.assert_not_called()
    assert not CustomAIModel.no_workspace_objects.filter(
        organization=organization, user_model_id="local-llama"
    ).exists()


@pytest.mark.django_db
def test_create_openai_with_key_sends_exactly_that_key(
    auth_client, organization, completion
):
    response = auth_client.post(
        CREATE_URL,
        _create_body("openai", {"key": USER_KEY, "api_base": API_BASE}),
        format="json",
    )

    assert response.status_code == 200, response.data
    completion.assert_called_once()
    kwargs = completion.call_args.kwargs
    assert kwargs["api_key"] == USER_KEY
    assert kwargs["api_base"] == API_BASE
    assert kwargs["model"] == "openai/local-llama"
    saved = CustomAIModel.no_workspace_objects.get(
        organization=organization, user_model_id="local-llama"
    )
    assert saved.actual_json == {"key": USER_KEY, "api_base": API_BASE}


@pytest.mark.django_db
def test_create_azure_with_whitespace_key_is_refused(
    auth_client, organization, completion
):
    config_json = {
        "api_base": AZURE_BASE,
        "api_version": "2024-02-15-preview",
        "api_key": "   ",
    }

    response = auth_client.post(
        CREATE_URL, _create_body("azure", config_json, "gpt-4o"), format="json"
    )

    assert response.status_code == 400, response.data
    assert AZURE_CREDENTIALS_REQUIRED in str(response.data)
    completion.assert_not_called()
    assert not CustomAIModel.no_workspace_objects.filter(
        organization=organization, user_model_id="gpt-4o"
    ).exists()


@pytest.mark.django_db
def test_create_azure_with_key_sends_exactly_that_key(auth_client, completion):
    config_json = {
        "api_base": AZURE_BASE,
        "api_version": "2024-02-15-preview",
        "api_key": USER_KEY,
    }

    response = auth_client.post(
        CREATE_URL, _create_body("azure", config_json, "gpt-4o"), format="json"
    )

    assert response.status_code == 200, response.data
    completion.assert_called_once()
    assert completion.call_args.kwargs["api_key"] == USER_KEY
    assert completion.call_args.kwargs["api_base"] == AZURE_BASE


@pytest.mark.django_db
@pytest.mark.parametrize(
    "config_json,key",
    [
        ({**AWS_CONFIG, "aws_secret_access_key": ""}, None),
        ({**AWS_CONFIG, "aws_access_key_id": "   "}, None),
        # A top-level key without a region is not a usable Bedrock API key,
        # and the saved config_json key is blank as well.
        ({"key": "   "}, USER_KEY),
        # A key alone has no region and stores no AWS credentials, so later
        # runs could not use it.
        ({}, USER_KEY),
    ],
    ids=["empty-secret", "whitespace-key-id", "blank-saved-key", "key-without-aws"],
)
def test_create_bedrock_without_usable_credentials_is_refused(
    auth_client, organization, completion, config_json, key
):
    model_id = "anthropic.claude-3-haiku-20240307-v1:0"

    response = auth_client.post(
        CREATE_URL, _create_body("bedrock", config_json, model_id, key), format="json"
    )

    assert response.status_code == 400, response.data
    completion.assert_not_called()
    assert not CustomAIModel.no_workspace_objects.filter(
        organization=organization, user_model_id=model_id
    ).exists()


# ---------------------------------------------------------------------------
# Edit
# ---------------------------------------------------------------------------


@pytest.mark.django_db
@pytest.mark.parametrize(
    "change",
    [
        {"config_json": {"key": "", "api_base": API_BASE}},
        {"config_json": {"key": "   ", "api_base": API_BASE}},
        {"config_json": {"api_base": API_BASE}},
        {"config_json": {"key": 42, "api_base": API_BASE}},
    ],
    ids=["empty", "whitespace", "missing", "not-a-string"],
)
def test_edit_openai_without_usable_key_is_refused(
    auth_client, organization, workspace, user, completion, change
):
    saved_config = {"key": USER_KEY, "api_base": API_BASE}
    model = _saved_model(
        organization, workspace, user, "openai", saved_config, "local-llama"
    )

    response = auth_client.patch(
        EDIT_URL, {"id": str(model.id), **change}, format="json"
    )

    assert response.status_code == 400, response.data
    assert API_KEY_REQUIRED in str(response.data)
    completion.assert_not_called()
    assert CustomAIModel.objects.get(id=model.id).actual_json == saved_config


@pytest.mark.django_db
def test_edit_with_key_and_blank_saved_config_is_refused(
    auth_client, organization, workspace, user, completion
):
    # config_json is what the edit saves, so its key is checked as well.
    saved_config = {"key": USER_KEY, "api_base": API_BASE}
    model = _saved_model(
        organization, workspace, user, "openai", saved_config, "local-llama"
    )

    response = auth_client.patch(
        EDIT_URL,
        {
            "id": str(model.id),
            "key": "synthetic-new-key",
            "config_json": {"key": "", "api_base": API_BASE},
        },
        format="json",
    )

    assert response.status_code == 400, response.data
    assert API_KEY_REQUIRED in str(response.data)
    completion.assert_not_called()
    assert CustomAIModel.objects.get(id=model.id).actual_json == saved_config


@pytest.mark.django_db
def test_edit_openai_with_key_sends_exactly_that_key(
    auth_client, organization, workspace, user, completion
):
    model = _saved_model(
        organization, workspace, user, "openai", {"key": USER_KEY}, "local-llama"
    )
    new_config = {"key": "synthetic-new-key", "api_base": API_BASE}

    response = auth_client.patch(
        EDIT_URL, {"id": str(model.id), "config_json": new_config}, format="json"
    )

    assert response.status_code == 200, response.data
    completion.assert_called_once()
    assert completion.call_args.kwargs["api_key"] == "synthetic-new-key"
    assert CustomAIModel.objects.get(id=model.id).actual_json == new_config


@pytest.mark.django_db
def test_edit_azure_without_usable_key_is_refused(
    auth_client, organization, workspace, user, completion
):
    saved_config = {
        "api_base": AZURE_BASE,
        "api_version": "2024-02-15-preview",
        "api_key": USER_KEY,
    }
    model = _saved_model(organization, workspace, user, "azure", saved_config, "gpt-4o")

    response = auth_client.patch(
        EDIT_URL,
        {"id": str(model.id), "config_json": {**saved_config, "api_key": " "}},
        format="json",
    )

    assert response.status_code == 400, response.data
    assert AZURE_CREDENTIALS_REQUIRED in str(response.data)
    completion.assert_not_called()


@pytest.mark.django_db
def test_edit_bedrock_without_usable_credentials_is_refused(
    auth_client, organization, workspace, user, completion
):
    model_id = "anthropic.claude-3-haiku-20240307-v1:0"
    model = _saved_model(
        organization, workspace, user, "bedrock", dict(AWS_CONFIG), model_id
    )

    response = auth_client.patch(
        EDIT_URL,
        {
            "id": str(model.id),
            "config_json": {**AWS_CONFIG, "aws_secret_access_key": ""},
        },
        format="json",
    )

    assert response.status_code == 400, response.data
    assert AWS_CREDENTIALS_REQUIRED in str(response.data)
    completion.assert_not_called()


# ---------------------------------------------------------------------------
# Run time
# ---------------------------------------------------------------------------


@pytest.mark.django_db
@pytest.mark.parametrize(
    "provider,key_config",
    [
        ("openai", {"key": "", "api_base": API_BASE}),
        ("openai", {"key": "   ", "api_base": API_BASE}),
        ("openai", {"api_base": API_BASE}),
        ("anthropic", {"api_key": "   "}),
        ("azure", {"api_base": AZURE_BASE, "api_version": "2024-02-15-preview"}),
        ("bedrock", {"aws_region_name": "us-east-1"}),
        # Rows saved from a create that sent only "key" hold no credentials.
        ("bedrock", None),
        # A Bedrock API key saved without its region.
        ("bedrock", {"key": USER_KEY}),
        ("vertex_ai", {"location": "us-central1"}),
        ("vertex_ai", {"project_id": "synthetic", "location": "us-central1"}),
        ("vertex_ai", {**SERVICE_ACCOUNT, "key": USER_KEY}),
    ],
)
def test_saved_model_without_usable_key_is_refused_before_any_call(
    organization, workspace, user, provider, key_config
):
    _saved_model(organization, workspace, user, provider, key_config, "saved-model")

    manager = LiteLLMModelManager("saved-model", organization_id=organization.id)
    with pytest.raises(InvalidCustomModelKeyError) as raised:
        manager.get_api_key(organization.id)

    # Callers that already answer a missing provider key with a 400 keep doing so.
    assert isinstance(raised.value, MissingProviderKeyError)
    assert raised.value.provider == provider
    assert "credentials" in str(raised.value)


@pytest.mark.django_db
@pytest.mark.parametrize(
    "provider,key_config",
    [
        ("openai", {"key": USER_KEY, "api_base": API_BASE}),
        ("openai", {"api_key": USER_KEY}),
        ("bedrock", dict(AWS_CONFIG)),
        ("vertex_ai", {**SERVICE_ACCOUNT, "location": "us-central1"}),
        ("custom", {"api_base": API_BASE, "headers": {}}),
    ],
)
def test_saved_model_with_usable_key_is_returned_unchanged(
    organization, workspace, user, provider, key_config
):
    _saved_model(organization, workspace, user, provider, key_config, "saved-model")

    manager = LiteLLMModelManager("saved-model", organization_id=organization.id)
    credentials = manager.get_api_key(organization.id)

    assert credentials == key_config


@pytest.fixture
def preview_dataset(organization, workspace):
    dataset = Dataset.objects.create(
        name="Custom model credentials fixture",
        organization=organization,
        workspace=workspace,
    )
    Row.objects.create(dataset=dataset, order=0)
    return dataset


def _preview_body(dataset, model):
    return {
        "dataset_id": str(dataset.id),
        "name": "Custom model credentials",
        "first_n_rows": 1,
        "config": {
            "model": model,
            "messages": [
                {"role": "user", "content": [{"type": "text", "text": "Say hello"}]}
            ],
            "output_format": "string",
        },
    }


@pytest.mark.django_db
def test_prompt_run_with_saved_blank_key_is_refused_without_provider_call(
    auth_client, organization, workspace, user, preview_dataset, monkeypatch
):
    provider = Mock(return_value=_completion_response())
    monkeypatch.setattr(litellm, "completion", provider)
    _saved_model(
        organization,
        workspace,
        user,
        "openai",
        {"key": "   ", "api_base": API_BASE},
        "saved-custom-model",
    )

    response = auth_client.post(
        PREVIEW_URL, _preview_body(preview_dataset, "saved-custom-model"), format="json"
    )

    assert response.status_code == 400, response.json()
    assert API_KEY_REQUIRED in str(response.json())
    provider.assert_not_called()


@pytest.mark.parametrize(
    "api_key",
    [
        {"api_key": "", "api_base": API_BASE},
        {"api_key": "   ", "api_base": API_BASE},
        {"api_base": API_BASE},
    ],
)
def test_run_payload_with_api_base_and_blank_key_is_refused(api_key):
    context = ModelHandlerContext(
        model="gpt-4o",
        messages=[{"role": "user", "content": "Hello"}],
        organization_id="synthetic-org",
        api_key=api_key,
        provider="openai",
    )

    with pytest.raises(CustomModelCredentialError):
        payload_builder.PayloadBuilder.build_llm_payload(
            context=context, provider="openai", api_key=api_key
        )


def test_run_payload_with_api_base_keeps_the_user_key():
    api_key = {"api_key": USER_KEY, "api_base": API_BASE}
    context = ModelHandlerContext(
        model="gpt-4o",
        messages=[{"role": "user", "content": "Hello"}],
        organization_id="synthetic-org",
        api_key=api_key,
        provider="openai",
    )

    payload = payload_builder.PayloadBuilder.build_llm_payload(
        context=context, provider="openai", api_key=dict(api_key)
    )

    assert payload["api_key"] == USER_KEY
    assert payload["api_base"] == API_BASE


@pytest.mark.django_db
def test_evaluator_call_with_blank_key_never_reaches_the_provider(monkeypatch):
    from agentic_eval.core.llm.llm import LLM

    monkeypatch.setattr(LLM, "_init_client", lambda *_: None)
    provider = Mock(return_value=_completion_response())
    monkeypatch.setattr("agentic_eval.core.llm.llm.litellm.completion", provider)
    llm = LLM(
        provider="openai",
        model_name="local-llama",
        api_key={"key": "   ", "api_base": API_BASE},
    )

    with pytest.raises(ValueError, match="API key is required"):
        llm.call_llm([{"role": "user", "content": "Score this."}], "openai")

    provider.assert_not_called()


@pytest.mark.django_db
def test_evaluator_call_with_saved_api_key_shape_sends_that_key(monkeypatch):
    from agentic_eval.core.llm.llm import LLM

    monkeypatch.setattr(LLM, "_init_client", lambda *_: None)
    seen = []

    def record(**kwargs):
        seen.append(kwargs)
        return _completion_response()

    monkeypatch.setattr("agentic_eval.core.llm.llm.litellm.completion", record)
    llm = LLM(
        provider="openai",
        model_name="local-llama",
        api_key={"api_key": USER_KEY, "api_base": API_BASE},
    )

    assert llm.call_llm([{"role": "user", "content": "Score this."}], "openai") == "ok"

    assert len(seen) == 1
    assert seen[0]["api_key"] == USER_KEY
    assert seen[0]["api_base"] == API_BASE


@pytest.mark.django_db
def test_create_azure_with_key_but_no_saved_config_is_refused(
    auth_client, organization, completion
):
    response = auth_client.post(
        CREATE_URL, _create_body("azure", {}, "gpt-4o", USER_KEY), format="json"
    )

    assert response.status_code == 400, response.data
    assert AZURE_CREDENTIALS_REQUIRED in str(response.data)
    completion.assert_not_called()


@pytest.mark.django_db
@pytest.mark.parametrize(
    "provider,api_key",
    [
        ("anthropic", {"api_key": "   "}),
        ("anthropic", {"api_base": API_BASE}),
        ("openai", {"key": ""}),
    ],
)
def test_evaluator_call_with_blank_dict_key_never_reaches_the_provider(
    monkeypatch, provider, api_key
):
    from agentic_eval.core.llm.llm import LLM

    monkeypatch.setattr(LLM, "_init_client", lambda *_: None)
    completion = Mock(return_value=_completion_response())
    monkeypatch.setattr("agentic_eval.core.llm.llm.litellm.completion", completion)
    llm = LLM(provider=provider, model_name="local-model", api_key=api_key)

    with pytest.raises(ValueError, match="API key is required"):
        llm.call_llm([{"role": "user", "content": "Score this."}], provider)

    completion.assert_not_called()


@pytest.mark.django_db
@pytest.mark.parametrize(
    "api_key",
    [
        {"apiKey": USER_KEY, "apiBase": AZURE_BASE, "apiVersion": "2024-02-15-preview"},
        {"key": USER_KEY, "api_base": AZURE_BASE, "api_version": "2024-02-15-preview"},
    ],
    ids=["camel-case", "key-shape"],
)
def test_evaluator_azure_call_sends_the_saved_key(monkeypatch, api_key):
    from agentic_eval.core.llm.llm import LLM

    monkeypatch.setattr(LLM, "_init_client", lambda *_: None)
    seen = []

    def record(**kwargs):
        seen.append(kwargs)
        return _completion_response()

    monkeypatch.setattr("agentic_eval.core.llm.llm.litellm.completion", record)
    llm = LLM(provider="azure", model_name="local-deployment", api_key=api_key)

    assert llm.call_llm([{"role": "user", "content": "Score this."}], "azure") == "ok"

    assert len(seen) == 1
    assert seen[0]["api_key"] == USER_KEY
    assert seen[0]["api_base"] == AZURE_BASE
    assert seen[0]["api_version"] == "2024-02-15-preview"
    assert not {"key", "apiKey", "apiBase", "apiVersion"} & seen[0].keys()


@pytest.mark.django_db
@pytest.mark.parametrize(
    "api_key",
    [
        {"api_base": AZURE_BASE, "api_version": "2024-02-15-preview"},
        {"apiKey": "   ", "apiBase": AZURE_BASE},
        {"key": "", "api_base": AZURE_BASE},
    ],
    ids=["missing", "blank-camel-case", "blank-key-shape"],
)
def test_evaluator_azure_call_with_blank_key_never_reaches_the_provider(
    monkeypatch, api_key
):
    from agentic_eval.core.llm.llm import LLM

    monkeypatch.setattr(LLM, "_init_client", lambda *_: None)
    completion = Mock(return_value=_completion_response())
    monkeypatch.setattr("agentic_eval.core.llm.llm.litellm.completion", completion)
    llm = LLM(provider="azure", model_name="local-deployment", api_key=api_key)

    with pytest.raises(ValueError, match="API key is required"):
        llm.call_llm([{"role": "user", "content": "Score this."}], "azure")

    completion.assert_not_called()


def _image_handler(api_key, provider="openai"):
    context = ModelHandlerContext(
        model="dall-e-3",
        messages=[{"role": "user", "content": "Draw a lighthouse"}],
        organization_id="synthetic-org",
        api_key=api_key,
        provider=provider,
    )
    return ImageHandler(context)


@pytest.mark.parametrize("provider", ["openai", "custom"])
@pytest.mark.parametrize(
    "api_key",
    [
        {"api_base": API_BASE, "headers": {}},
        {"api_key": "   ", "api_base": API_BASE},
    ],
    ids=["no-key", "blank-key"],
)
def test_image_run_with_api_base_and_no_key_never_reaches_the_provider(
    monkeypatch, api_key, provider
):
    generate = Mock()
    monkeypatch.setattr(litellm, "image_generation", generate)

    with pytest.raises(CustomModelCredentialError, match=API_KEY_REQUIRED):
        _image_handler(api_key, provider)._image_generation_response(start_time=0.0)

    generate.assert_not_called()


def test_image_run_with_api_base_sends_the_saved_key(monkeypatch):
    # Stop right after the provider call; only its arguments matter here.
    generate = Mock(side_effect=RuntimeError("provider called"))
    monkeypatch.setattr(litellm, "image_generation", generate)
    handler = _image_handler({"api_key": USER_KEY, "api_base": API_BASE})

    with pytest.raises(RuntimeError, match="provider called"):
        handler._image_generation_response(start_time=0.0)

    assert generate.call_args.kwargs["api_key"] == USER_KEY
    assert generate.call_args.kwargs["api_base"] == API_BASE


def test_custom_model_key_error_keeps_its_own_message():
    custom = InvalidCustomModelKeyError("openai", API_KEY_REQUIRED)
    missing = MissingProviderKeyError("openai")

    assert API_KEY_REQUIRED in provider_key_error_message(custom)
    assert provider_key_error_message(custom) == str(custom)
    assert provider_key_error_message(missing) == missing_provider_key_message("openai")


@pytest.mark.django_db
@pytest.mark.parametrize(
    "provider,api_key,expected",
    [
        ("bedrock", dict(AWS_CONFIG), {**AWS_CONFIG}),
        (
            "bedrock",
            {"key": USER_KEY, "aws_region_name": "us-east-1"},
            {"api_key": USER_KEY, "aws_region_name": "us-east-1"},
        ),
        ("sagemaker", dict(AWS_CONFIG), {**AWS_CONFIG}),
    ],
)
def test_evaluator_aws_call_sends_the_saved_credentials(
    monkeypatch, provider, api_key, expected
):
    from agentic_eval.core.llm.llm import LLM

    monkeypatch.setattr(LLM, "_init_client", lambda *_: None)
    completion = Mock(return_value=_completion_response())
    monkeypatch.setattr("agentic_eval.core.llm.llm.litellm.completion", completion)
    llm = LLM(provider=provider, model_name="local-model", api_key=api_key)

    assert llm.call_llm([{"role": "user", "content": "Score this."}], provider) == "ok"

    kwargs = completion.call_args.kwargs
    assert {name: kwargs.get(name) for name in expected} == expected
    assert "key" not in kwargs


@pytest.mark.django_db
@pytest.mark.parametrize(
    "provider,api_key",
    [
        ("bedrock", {"aws_region_name": "us-east-1"}),
        ("bedrock", {"key": "   "}),
        # A Bedrock API key without its region.
        ("bedrock", {"key": USER_KEY}),
        ("sagemaker", {"key": USER_KEY}),
        ("sagemaker", {**AWS_CONFIG, "aws_secret_access_key": ""}),
    ],
)
def test_evaluator_aws_call_without_credentials_never_reaches_the_provider(
    monkeypatch, provider, api_key
):
    from agentic_eval.core.llm.llm import LLM

    monkeypatch.setattr(LLM, "_init_client", lambda *_: None)
    completion = Mock(return_value=_completion_response())
    monkeypatch.setattr("agentic_eval.core.llm.llm.litellm.completion", completion)
    llm = LLM(provider=provider, model_name="local-model", api_key=api_key)

    with pytest.raises(ValueError, match="AWS models need"):
        llm.call_llm([{"role": "user", "content": "Score this."}], provider)

    completion.assert_not_called()
