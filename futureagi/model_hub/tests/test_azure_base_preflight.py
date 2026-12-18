"""Azure base URL validation in normalization and credential preflight."""

import socket
from unittest.mock import Mock

import pytest

from agentic_eval.core_evals.run_prompt.runprompt_handlers import ModelHandlerContext
from agentic_eval.core_evals.run_prompt.runprompt_handlers.utils import payload_builder
from model_hub.models.api_key import ApiKey
from model_hub.models.custom_models import CustomAIModel
from model_hub.utils.azure_endpoints import (
    is_valid_azure_api_base,
    normalize_azure_custom_model_config,
)
from model_hub.utils.custom_model_credentials import (
    AZURE_CREDENTIALS_REQUIRED,
    CustomModelCredentialError,
    audio_credential_kwargs,
    check_litellm_payload_credentials,
    custom_model_credential_error,
)
from model_hub.utils.utils import validate_model_working


@pytest.fixture(autouse=True)
def _stub_synthetic_endpoint_dns(monkeypatch):
    real_getaddrinfo = socket.getaddrinfo

    def fake_getaddrinfo(host, port, *args, **kwargs):
        if host in {"synthetic.openai.azure.com", "proxy.example.test"}:
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0))]
        return real_getaddrinfo(host, port, *args, **kwargs)

    monkeypatch.setattr("tfc.utils.ssrf_guard.socket.getaddrinfo", fake_getaddrinfo)


API_KEYS_URL = "/model-hub/api-keys/"
CREATE_URL = "/model-hub/custom_models/create/"
EDIT_URL = "/model-hub/custom_models/edit/"
USER_KEY = "synthetic-user-key"
AZURE_BASE = "https://synthetic.openai.azure.com"
API_VERSION = "2024-02-15-preview"

INVALID_AZURE_BASES = [
    pytest.param("https://", id="https-hostless"),
    pytest.param("http://", id="http-hostless"),
    pytest.param("https:///", id="https-slash-only"),
    pytest.param("https:///anthropic", id="https-hostless-foundry-anthropic"),
    pytest.param("https:///api/projects/proj", id="https-hostless-foundry-project"),
    pytest.param("https://:443", id="port-without-host"),
    pytest.param("https://user@", id="userinfo-without-host"),
    pytest.param("https://user:pass@synthetic.openai.azure.com", id="userinfo-host"),
    pytest.param("https://[]", id="empty-ipv6"),
    pytest.param("https://[bad", id="malformed-ipv6"),
    pytest.param("https://synthetic.openai.azure.com:99999", id="port-out-of-range"),
    pytest.param("https://synthetic.openai.azure.com:0", id="port-zero"),
    pytest.param("https:synthetic.openai.azure.com", id="opaque-https"),
    pytest.param("/anthropic", id="path-only"),
    pytest.param("//synthetic.openai.azure.com", id="scheme-relative"),
    pytest.param("://synthetic.openai.azure.com", id="empty-scheme-separator"),
    pytest.param("ftp://synthetic.openai.azure.com", id="ftp-scheme"),
    pytest.param("file:///etc/passwd", id="file-scheme"),
    pytest.param("javascript:alert(1)", id="javascript-scheme"),
    pytest.param("gopher://127.0.0.1:70", id="gopher-scheme"),
    pytest.param("   ", id="whitespace-only"),
    pytest.param("https://bad host.example.test", id="embedded-space"),
    pytest.param("https://synthetic.openai.azure.com\r\n", id="trailing-crlf"),
    pytest.param("https://synthetic.openai.azure.com\\@evil.test", id="backslash"),
    pytest.param(123, id="non-string"),
]


@pytest.mark.parametrize("endpoint_type", ["legacy", "foundry"])
@pytest.mark.parametrize("api_base", INVALID_AZURE_BASES)
def test_normalize_azure_rejects_hostless_and_disallowed_scheme_bases(
    endpoint_type, api_base
):
    normalized = normalize_azure_custom_model_config(
        {
            "api_base": api_base,
            "api_key": USER_KEY,
            "azure_endpoint_type": endpoint_type,
        }
    )

    assert normalized["api_base"] == ""


@pytest.mark.parametrize(
    "api_base,endpoint_type,expected",
    [
        (
            "https://res.openai.azure.com/openai/deployments/d?api-version=2024-10-21",
            "legacy",
            "https://res.openai.azure.com",
        ),
        (
            "HTTP://proxy.example.test:8080/models",
            "foundry",
            "http://proxy.example.test:8080",
        ),
        (
            "https://res.services.ai.azure.com/anthropic",
            "foundry",
            "https://res.services.ai.azure.com/anthropic",
        ),
        (
            "https://[2001:db8::1]:443/v1",
            "foundry",
            "https://[2001:db8::1]:443",
        ),
        (
            "  https://res.openai.azure.com  ",
            "legacy",
            "https://res.openai.azure.com",
        ),
        (
            "res.openai.azure.com/openai/deployments/d",
            "legacy",
            "https://res.openai.azure.com",
        ),
    ],
)
def test_normalize_azure_accepts_valid_bases(api_base, endpoint_type, expected):
    normalized = normalize_azure_custom_model_config(
        {
            "api_base": api_base,
            "api_key": USER_KEY,
            "azure_endpoint_type": endpoint_type,
        }
    )

    assert normalized["api_base"] == expected


@pytest.mark.parametrize("api_base", INVALID_AZURE_BASES)
def test_is_valid_azure_api_base_rejects_invalid_values(api_base):
    assert is_valid_azure_api_base(api_base) is False


@pytest.mark.parametrize(
    "api_base,expected",
    [
        ("https://synthetic.openai.azure.com", True),
        ("HTTP://proxy.example.test:8080", True),
        ("https://[2001:db8::1]:443/anthropic", True),
        ("  https://synthetic.openai.azure.com  ", True),
        ("synthetic.openai.azure.com", False),
        ("synthetic.openai.azure.com/openai/deployments/d", False),
        (None, False),
        ("", False),
    ],
)
def test_is_valid_azure_api_base_scheme_and_host_controls(api_base, expected):
    assert is_valid_azure_api_base(api_base) is expected


@pytest.mark.parametrize("provider", ["azure", "azure_ai"])
@pytest.mark.parametrize(
    "api_base",
    [
        "https://",
        "http://",
        "https:///anthropic",
        "https://:443",
        "https://user@",
        "ftp://synthetic.openai.azure.com",
        "file:///etc/passwd",
        "//synthetic.openai.azure.com",
        "/anthropic",
    ],
)
def test_custom_model_credential_error_refuses_invalid_azure_base(provider, api_base):
    snake_error = custom_model_credential_error(
        provider, {"api_key": USER_KEY, "api_base": api_base}
    )
    camel_error = custom_model_credential_error(
        provider, {"apiKey": USER_KEY, "apiBase": api_base}
    )

    assert snake_error == AZURE_CREDENTIALS_REQUIRED
    assert camel_error == AZURE_CREDENTIALS_REQUIRED


@pytest.mark.parametrize("provider", ["azure", "azure_ai"])
@pytest.mark.parametrize("field", ["api_base", "apiBase"])
def test_stored_azure_host_gets_https_before_payload_preflight(
    monkeypatch, provider, field
):
    from agentic_eval.core_evals.run_prompt.litellm_models import LiteLLMModelManager

    config = {
        field: "synthetic.openai.azure.com",
        "api_version": API_VERSION,
        "api_key": USER_KEY,
    }
    entry = Mock(provider=provider, key=None, actual_json=config)
    manager = LiteLLMModelManager("gpt-4o")
    monkeypatch.setattr(manager, "_find_api_key_entry", Mock(return_value=entry))
    saved = manager.get_provider_api_key("org", provider, workspace_id="workspace")
    context = ModelHandlerContext(
        model="gpt-4o",
        messages=[{"role": "user", "content": "Hello"}],
        organization_id="org",
        api_key=saved,
        provider=provider,
    )
    payload = payload_builder.PayloadBuilder.build_llm_payload(
        context=context, provider=provider, api_key=saved
    )
    assert payload["api_base"] == AZURE_BASE
    assert saved[field] == "synthetic.openai.azure.com"


@pytest.mark.parametrize("org_credential", [True, False])
@pytest.mark.parametrize("provider", ["azure", "azure_ai"])
@pytest.mark.parametrize(
    "api_base",
    [
        "https://",
        "http://",
        "https:///anthropic",
        "https://:443",
        "https://user@",
        "ftp://synthetic.openai.azure.com",
        "file:///etc/passwd",
        "javascript:alert(1)",
        "synthetic.openai.azure.com",
        "   ",
    ],
)
def test_payload_preflight_refuses_invalid_azure_base(
    org_credential, provider, api_base
):
    payload = {"model": "gpt-4o", "api_key": USER_KEY, "api_base": api_base}

    with pytest.raises(CustomModelCredentialError) as raised:
        check_litellm_payload_credentials(
            payload, provider, org_credential=org_credential
        )

    assert str(raised.value) == AZURE_CREDENTIALS_REQUIRED


def test_payload_preflight_checks_custom_llm_provider_and_azure_endpoint():
    with pytest.raises(CustomModelCredentialError) as raised:
        check_litellm_payload_credentials(
            {
                "model": "gpt-4o",
                "custom_llm_provider": "azure",
                "api_key": USER_KEY,
                "api_base": "https://",
            },
            "openai",
            org_credential=True,
        )
    assert str(raised.value) == AZURE_CREDENTIALS_REQUIRED

    with pytest.raises(CustomModelCredentialError) as raised:
        check_litellm_payload_credentials(
            {
                "model": "gpt-4o",
                "api_key": USER_KEY,
                "azure_endpoint": "https://",
            },
            "azure",
            org_credential=False,
        )
    assert str(raised.value) == AZURE_CREDENTIALS_REQUIRED

    # Valid Azure payloads and managed Azure calls without an endpoint still pass.
    check_litellm_payload_credentials(
        {"model": "gpt-4o", "api_key": USER_KEY, "api_base": AZURE_BASE},
        "azure",
        org_credential=True,
    )
    check_litellm_payload_credentials({"model": "azure/gpt-4o"}, "azure")


@pytest.mark.django_db
@pytest.mark.parametrize(
    "api_base",
    ["https://", "https:///anthropic", "ftp://synthetic.openai.azure.com"],
    ids=["hostless", "hostless-foundry", "ftp-scheme"],
)
def test_create_azure_model_with_invalid_base_is_refused(
    auth_client, organization, monkeypatch, api_base
):
    completion = Mock()
    monkeypatch.setattr("model_hub.utils.utils.litellm.completion", completion)
    body = {
        "model_provider": "azure",
        "model_name": "gpt-4o",
        "input_token_cost": 0,
        "output_token_cost": 0,
        "config_json": {
            "api_base": api_base,
            "api_key": USER_KEY,
            "api_version": API_VERSION,
        },
    }

    response = auth_client.post(CREATE_URL, body, format="json")

    assert response.status_code == 400, response.data
    assert api_base not in str(response.data)
    completion.assert_not_called()
    assert not CustomAIModel.no_workspace_objects.filter(
        organization=organization, user_model_id="gpt-4o"
    ).exists()


@pytest.mark.django_db
def test_edit_and_provider_key_save_refuse_hostless_azure_base(
    auth_client, organization, workspace, user, monkeypatch
):
    completion = Mock()
    monkeypatch.setattr("model_hub.utils.utils.litellm.completion", completion)
    saved_config = {
        "api_base": AZURE_BASE,
        "api_version": API_VERSION,
        "api_key": USER_KEY,
    }
    model = CustomAIModel.objects.create(
        user_model_id="gpt-4o",
        provider="azure",
        input_token_cost=0,
        output_token_cost=0,
        organization=organization,
        workspace=workspace,
        user=user,
        key_config=saved_config,
    )

    edit_response = auth_client.patch(
        EDIT_URL,
        {"id": str(model.id), "config_json": {**saved_config, "api_base": "https://"}},
        format="json",
    )

    assert edit_response.status_code == 400, edit_response.data
    assert AZURE_CREDENTIALS_REQUIRED in str(edit_response.data)
    assert CustomAIModel.objects.get(id=model.id).actual_json == saved_config
    completion.assert_not_called()

    key_response = auth_client.post(
        API_KEYS_URL,
        {
            "provider": "azure",
            "config_json": {
                "api_base": "https://",
                "api_key": USER_KEY,
                "api_version": API_VERSION,
            },
        },
        format="json",
    )

    assert key_response.status_code == 400, key_response.data
    assert AZURE_CREDENTIALS_REQUIRED in str(key_response.data)
    assert not ApiKey.no_workspace_objects.filter(
        organization=organization, provider="azure"
    ).exists()


@pytest.mark.django_db
def test_runtime_azure_preflight_refuses_hostless_base(monkeypatch):
    from agentic_eval.core.llm.llm import LLM

    bad_config = {
        "api_base": "https://",
        "api_key": USER_KEY,
        "api_version": API_VERSION,
    }

    # 1. PayloadBuilder path
    context = ModelHandlerContext(
        model="gpt-4o",
        messages=[{"role": "user", "content": "Hello"}],
        organization_id="synthetic-org",
        api_key=dict(bad_config),
        provider="azure",
    )
    with pytest.raises(CustomModelCredentialError) as raised:
        payload_builder.PayloadBuilder.build_llm_payload(
            context=context, provider="azure", api_key=dict(bad_config)
        )
    assert str(raised.value) == AZURE_CREDENTIALS_REQUIRED

    # 2. Evaluator LLM path (copies saved.get("api_base") before payload check)
    monkeypatch.setattr(LLM, "_init_client", lambda *_: None)
    completion = Mock()
    monkeypatch.setattr("agentic_eval.core.llm.llm.litellm.completion", completion)
    llm = LLM(provider="azure", model_name="local-deployment", api_key=dict(bad_config))
    with pytest.raises(ValueError) as llm_raised:
        llm.call_llm([{"role": "user", "content": "Score this."}], "azure")
    assert AZURE_CREDENTIALS_REQUIRED in str(llm_raised.value)
    assert isinstance(llm_raised.value.__cause__, CustomModelCredentialError)
    completion.assert_not_called()

    # 3. Audio credentials path
    with pytest.raises(CustomModelCredentialError) as raised:
        audio_credential_kwargs(dict(bad_config), "azure", "tts-1")
    assert str(raised.value) == AZURE_CREDENTIALS_REQUIRED

    # 4. Direct validation helper
    validation_completion = Mock()
    monkeypatch.setattr(
        "model_hub.utils.utils.litellm.completion", validation_completion
    )
    result = validate_model_working("gpt-4o", dict(bad_config), "azure")
    assert isinstance(result, Exception)
    assert str(result) == AZURE_CREDENTIALS_REQUIRED
    validation_completion.assert_not_called()
