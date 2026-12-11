"""API base URL validation and error handling for OpenAI and Azure custom models."""

import socket
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from rest_framework import status
from rest_framework.test import APIClient

from agentic_eval.core_evals.run_prompt.runprompt_handlers.utils import payload_builder
from model_hub.models.custom_models import CustomAIModel
from model_hub.utils.custom_model_credentials import (
    API_BASE_NOT_ALLOWED,
    MODEL_VALIDATION_FAILED,
    CustomModelCredentialError,
    check_litellm_payload_credentials,
)

CREATE_URL = "/model-hub/custom_models/create/"
EDIT_URL = "/model-hub/custom_models/edit/"
LOGIN_URL = "/accounts/token/"
USER_PASSWORD = "testpassword123"
PUBLIC_IP = "93.184.216.34"
PUBLIC_OPENAI_BASE = "https://public-openai.example.com/v1"
PUBLIC_AZURE_BASE = "https://public-resource.openai.azure.com"


def _addrinfo(*ips: str):
    records = []
    for ip in ips:
        family = socket.AF_INET6 if ":" in ip else socket.AF_INET
        sockaddr = (ip, 0, 0, 0) if family == socket.AF_INET6 else (ip, 0)
        records.append((family, socket.SOCK_STREAM, 6, "", sockaddr))
    return records


def _completion_response():
    return SimpleNamespace(
        choices=[
            SimpleNamespace(message=SimpleNamespace(content="ok"), finish_reason="stop")
        ],
        usage=SimpleNamespace(total_tokens=2, prompt_tokens=1, completion_tokens=1),
    )


def _provider_config(provider: str, api_base: str) -> dict[str, str]:
    if provider == "azure":
        return {
            "api_key": "synthetic-azure-key",
            "api_base": api_base,
            "api_version": "2024-06-01",
        }
    return {"key": "synthetic-openai-key", "api_base": api_base}


def _create_payload(
    provider: str, api_base: str, model_name: str = "custom-test-model"
) -> dict[str, object]:
    return {
        "model_provider": provider,
        "model_name": model_name,
        "input_token_cost": 0.0,
        "output_token_cost": 0.0,
        "config_json": _provider_config(provider, api_base),
    }


@pytest.fixture
def jwt_client(user, organization, workspace):
    """Real JWT client authenticated through POST /accounts/token/."""
    client = APIClient()
    login = client.post(
        LOGIN_URL,
        {"email": user.email, "password": USER_PASSWORD},
        format="json",
    )
    assert login.status_code == status.HTTP_200_OK, login.data
    client.credentials(
        HTTP_AUTHORIZATION=f"Bearer {login.data['access']}",
        HTTP_X_ORGANIZATION_ID=str(organization.id),
        HTTP_X_WORKSPACE_ID=str(workspace.id),
    )
    return client


@pytest.fixture
def mock_completion(monkeypatch):
    mock = Mock(return_value=_completion_response())
    monkeypatch.setattr("model_hub.utils.utils.litellm.completion", mock)
    return mock


@pytest.mark.django_db
@pytest.mark.parametrize("provider", ["openai", "azure"])
@pytest.mark.parametrize(
    "api_base",
    [
        "http://169.254.169.254/latest/meta-data/",
        "http://127.0.0.1:8000/v1",
        "http://localhost:8000/v1",
        "http://10.0.0.5:8080/v1",
        "http://[::1]:8000/v1",
        "http://[::ffff:169.254.169.254]/v1",
        "http://metadata.google.internal/computeMetadata/v1/",
        "http://redis:6379/v1",
        "https://user:pass@public-openai.example.com/v1",
        "ftp://public-openai.example.com/v1",
        "http://0.0.0.0:8000/v1",
        "https://",
    ],
    ids=[
        "imds",
        "loopback-v4",
        "localhost",
        "rfc1918",
        "loopback-v6",
        "v4-mapped-imds",
        "gcp-metadata",
        "single-label",
        "userinfo",
        "non-http-scheme",
        "unspecified-v4",
        "hostless",
    ],
)
def test_create_blocks_unsafe_api_base_for_openai_and_azure(
    jwt_client, organization, mock_completion, provider, api_base
):
    response = jwt_client.post(
        CREATE_URL,
        _create_payload(provider, api_base, f"blocked-{provider}"),
        format="json",
    )

    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.data
    assert response.data["message"] == API_BASE_NOT_ALLOWED
    mock_completion.assert_not_called()
    assert not CustomAIModel.no_workspace_objects.filter(
        organization=organization, user_model_id=f"blocked-{provider}"
    ).exists()


@pytest.mark.django_db
def test_create_azure_foundry_without_api_version_blocks_internal_api_base(
    jwt_client, organization, mock_completion
):
    response = jwt_client.post(
        CREATE_URL,
        {
            "model_provider": "azure",
            "model_name": "blocked-foundry",
            "input_token_cost": 0.0,
            "output_token_cost": 0.0,
            "config_json": {
                "api_key": "synthetic-azure-key",
                "api_base": "http://169.254.169.254/latest/meta-data/",
                "azure_endpoint_type": "foundry",
            },
        },
        format="json",
    )

    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.data
    assert response.data["message"] == API_BASE_NOT_ALLOWED
    mock_completion.assert_not_called()
    assert not CustomAIModel.no_workspace_objects.filter(
        organization=organization, user_model_id="blocked-foundry"
    ).exists()


@pytest.mark.django_db
@pytest.mark.parametrize("provider", ["openai", "azure"])
@pytest.mark.parametrize(
    "resolved_ips",
    [
        ("10.0.0.8",),
        ("169.254.169.254",),
        ("127.0.0.1",),
        (PUBLIC_IP, "127.0.0.1"),
    ],
    ids=["rfc1918-dns", "imds-dns", "loopback-dns", "mixed-public-and-loopback"],
)
def test_create_blocks_dns_resolving_to_non_public_address(
    jwt_client, organization, mock_completion, monkeypatch, provider, resolved_ips
):
    monkeypatch.setattr(
        "tfc.utils.ssrf_guard.socket.getaddrinfo",
        lambda host, port, *args, **kwargs: _addrinfo(*resolved_ips),
    )
    api_base = PUBLIC_AZURE_BASE if provider == "azure" else PUBLIC_OPENAI_BASE

    response = jwt_client.post(
        CREATE_URL,
        _create_payload(provider, api_base, f"dns-blocked-{provider}"),
        format="json",
    )

    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.data
    assert response.data["message"] == API_BASE_NOT_ALLOWED
    mock_completion.assert_not_called()
    assert not CustomAIModel.no_workspace_objects.filter(
        organization=organization, user_model_id=f"dns-blocked-{provider}"
    ).exists()


@pytest.mark.django_db
@pytest.mark.parametrize("provider", ["openai", "azure"])
def test_create_blocks_dns_rebinding_before_validation_call(
    jwt_client, organization, mock_completion, monkeypatch, provider
):
    # Preflight checks api_key_params and config_copy; validate_model_working
    # and _validated_completion re-resolve DNS right before litellm.completion.
    answers = iter(
        [
            _addrinfo(PUBLIC_IP),
            _addrinfo(PUBLIC_IP),
            _addrinfo(PUBLIC_IP),
            _addrinfo("169.254.169.254"),
        ]
    )

    def _rebind_lookup(host, port, *args, **kwargs):
        return next(answers, _addrinfo("169.254.169.254"))

    monkeypatch.setattr("tfc.utils.ssrf_guard.socket.getaddrinfo", _rebind_lookup)
    api_base = PUBLIC_AZURE_BASE if provider == "azure" else PUBLIC_OPENAI_BASE

    response = jwt_client.post(
        CREATE_URL,
        _create_payload(provider, api_base, f"rebind-{provider}"),
        format="json",
    )

    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.data
    assert response.data["message"] == API_BASE_NOT_ALLOWED
    mock_completion.assert_not_called()
    assert not CustomAIModel.no_workspace_objects.filter(
        organization=organization, user_model_id=f"rebind-{provider}"
    ).exists()


@pytest.mark.django_db
@pytest.mark.parametrize("provider", ["openai", "azure"])
def test_create_masks_upstream_validation_error_text(
    jwt_client, organization, monkeypatch, provider
):
    monkeypatch.setattr(
        "tfc.utils.ssrf_guard.socket.getaddrinfo",
        lambda host, port, *args, **kwargs: _addrinfo(PUBLIC_IP),
    )
    leaked_marker = "internal-service-banner-secret-xyz"
    internal_target = "http://10.0.0.5:8080/internal-admin"
    monkeypatch.setattr(
        "model_hub.utils.utils.litellm.completion",
        Mock(
            side_effect=RuntimeError(
                f"litellm.APIConnectionError: {leaked_marker} {internal_target}"
            )
        ),
    )
    mock_logger = Mock()
    monkeypatch.setattr("model_hub.utils.utils.logger", mock_logger)
    api_base = PUBLIC_AZURE_BASE if provider == "azure" else PUBLIC_OPENAI_BASE

    response = jwt_client.post(
        CREATE_URL,
        _create_payload(provider, api_base, f"masked-err-{provider}"),
        format="json",
    )

    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.data
    assert response.data["message"] == MODEL_VALIDATION_FAILED
    raw_body = response.content.decode("utf-8", errors="replace")
    assert leaked_marker not in raw_body
    assert internal_target not in raw_body
    mock_logger.warning.assert_called_once_with(
        "custom_model_validation_failed",
        provider=provider,
        error_type="RuntimeError",
    )
    assert leaked_marker not in str(mock_logger.warning.call_args)
    assert not CustomAIModel.no_workspace_objects.filter(
        organization=organization, user_model_id=f"masked-err-{provider}"
    ).exists()


@pytest.mark.django_db
@pytest.mark.parametrize("provider", ["openai", "azure"])
def test_edit_blocks_unsafe_api_base_and_preserves_saved_model(
    jwt_client, organization, workspace, user, mock_completion, monkeypatch, provider
):
    initial_base = PUBLIC_AZURE_BASE if provider == "azure" else PUBLIC_OPENAI_BASE
    initial_config = _provider_config(provider, initial_base)
    saved = CustomAIModel.objects.create(
        user_model_id=f"existing-{provider}",
        provider=provider,
        input_token_cost=0.0,
        output_token_cost=0.0,
        organization=organization,
        workspace=workspace,
        user=user,
        key_config=initial_config,
    )

    imds_response = jwt_client.patch(
        EDIT_URL,
        {
            "id": str(saved.id),
            "config_json": _provider_config(
                provider, "http://169.254.169.254/latest/meta-data/"
            ),
        },
        format="json",
    )
    assert imds_response.status_code == status.HTTP_400_BAD_REQUEST, imds_response.data
    assert imds_response.data["message"] == API_BASE_NOT_ALLOWED

    monkeypatch.setattr(
        "tfc.utils.ssrf_guard.socket.getaddrinfo",
        lambda host, port, *args, **kwargs: _addrinfo("10.0.0.9"),
    )
    dns_response = jwt_client.patch(
        EDIT_URL,
        {
            "id": str(saved.id),
            "config_json": _provider_config(provider, initial_base),
        },
        format="json",
    )
    assert dns_response.status_code == status.HTTP_400_BAD_REQUEST, dns_response.data
    assert dns_response.data["message"] == API_BASE_NOT_ALLOWED
    mock_completion.assert_not_called()
    assert (
        CustomAIModel.no_workspace_objects.get(id=saved.id).actual_json
        == initial_config
    )


@pytest.mark.django_db
@pytest.mark.parametrize("provider", ["openai", "azure"])
def test_create_accepts_public_api_base_and_runtime_rechecks_dns_rebind(
    jwt_client, organization, mock_completion, monkeypatch, provider
):
    current_ips = [PUBLIC_IP]
    monkeypatch.setattr(
        "tfc.utils.ssrf_guard.socket.getaddrinfo",
        lambda host, port, *args, **kwargs: _addrinfo(*current_ips),
    )
    api_base = PUBLIC_AZURE_BASE if provider == "azure" else PUBLIC_OPENAI_BASE
    model_name = f"public-{provider}"

    response = jwt_client.post(
        CREATE_URL,
        _create_payload(provider, api_base, model_name),
        format="json",
    )

    assert response.status_code == status.HTTP_200_OK, response.data
    mock_completion.assert_called_once()
    assert mock_completion.call_args.kwargs["api_base"] == api_base
    saved = CustomAIModel.no_workspace_objects.get(
        organization=organization, user_model_id=model_name
    )

    # Runtime payload building re-resolves DNS and blocks a rebound address.
    current_ips[:] = ["169.254.169.254"]
    runtime_payload = {"model": model_name}
    with pytest.raises(CustomModelCredentialError, match=r"valid public http\(s\)"):
        payload_builder.PayloadBuilder._add_api_key(
            runtime_payload, provider, saved.actual_json
        )
    with pytest.raises(CustomModelCredentialError, match=r"valid public http\(s\)"):
        check_litellm_payload_credentials(
            {
                "model": f"openai/{model_name}" if provider == "openai" else model_name,
                "api_key": "synthetic-key",
                "api_base": api_base,
            },
            provider,
            org_credential=True,
        )
