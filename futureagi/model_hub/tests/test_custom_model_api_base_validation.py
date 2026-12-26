"""API base URL validation and error handling for OpenAI and Azure custom models."""

import asyncio
import socket
from types import SimpleNamespace
from unittest.mock import Mock

import httpcore
import httpx
import litellm
import pytest
from openai import OpenAIError
from rest_framework import status
from rest_framework.test import APIClient

from agentic_eval.core_evals.run_prompt.litellm_response import RunPrompt
from agentic_eval.core_evals.run_prompt.runprompt_handlers import ModelHandlerContext
from agentic_eval.core_evals.run_prompt.runprompt_handlers.handlers import ImageHandler
from agentic_eval.core_evals.run_prompt.runprompt_handlers.handlers.llm_handler import (
    LLMHandler,
)
from agentic_eval.core_evals.run_prompt.runprompt_handlers.utils import payload_builder
from model_hub.models.custom_models import CustomAIModel
from model_hub.utils import model_endpoints
from model_hub.utils import utils as model_hub_utils
from model_hub.utils.custom_model_credentials import (
    API_BASE_NOT_ALLOWED,
    AZURE_CREDENTIALS_REQUIRED,
    AZURE_IMAGE_API_BASE_NOT_ALLOWED,
    MODEL_VALIDATION_FAILED,
    CustomModelCredentialError,
    check_litellm_payload_credentials,
    custom_model_credential_error,
)
from model_hub.utils.litellm_client_guard import (
    async_guarded_litellm_client,
    guarded_litellm_client,
)
from tfc.utils.ssrf_guard import (
    DENY_PRIVATE_MODEL_ENDPOINTS_ENV,
    EndpointPolicy,
    SsrfBlocked,
)

CREATE_URL = "/model-hub/custom_models/create/"
EDIT_URL = "/model-hub/custom_models/edit/"
LOGIN_URL = "/accounts/token/"
USER_PASSWORD = "testpassword123"
PUBLIC_IP = "93.184.216.34"
PUBLIC_OPENAI_BASE = "https://public-openai.example.com/v1"
PUBLIC_AZURE_BASE = "https://public-resource.openai.azure.com"
PUBLIC_FOUNDRY_BASE = "https://public-resource.services.ai.azure.com"


class _Connected(Exception):
    """Raised by the stand-in httpcore backend when a TCP connect is attempted."""


class _OneResponseStream(httpcore.NetworkStream):
    """Minimal httpcore stream returning a single raw HTTP response."""

    def __init__(self, raw: bytes) -> None:
        self._raw = raw

    def read(self, max_bytes, timeout=None):
        chunk, self._raw = self._raw[:max_bytes], self._raw[max_bytes:]
        return chunk

    def write(self, buffer, timeout=None):
        return None

    def close(self):
        return None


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


@pytest.fixture(autouse=True)
def _public_api_bases_only(monkeypatch):
    """Tests here run under the public-only rule, as on a managed cloud
    deployment; the self-hosted default has its own test below."""
    monkeypatch.setenv(DENY_PRIVATE_MODEL_ENDPOINTS_ENV, "true")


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


@pytest.mark.django_db
@pytest.mark.parametrize(
    "provider,api_base",
    [
        ("openai", "http://10.0.0.5:8080/v1"),
        ("openai", "http://vllm:8000/v1"),
        ("azure", "http://10.0.0.5:8080"),
    ],
    ids=["openai-address", "openai-service-name", "azure-address"],
)
def test_self_hosted_private_api_base_saves_and_runs_by_default(
    jwt_client,
    organization,
    mock_completion,
    monkeypatch,
    settings,
    provider,
    api_base,
):
    monkeypatch.delenv("CLOUD_DEPLOYMENT", raising=False)
    settings.CLOUD_DEPLOYMENT = ""
    monkeypatch.delenv(DENY_PRIVATE_MODEL_ENDPOINTS_ENV)
    monkeypatch.setattr(
        "tfc.utils.ssrf_guard.socket.getaddrinfo",
        lambda host, port, *args, **kwargs: _addrinfo("172.18.0.5"),
    )
    model_name = f"private-{provider}"

    response = jwt_client.post(
        CREATE_URL,
        _create_payload(provider, api_base, model_name),
        format="json",
    )

    assert response.status_code == status.HTTP_200_OK, response.data
    assert mock_completion.call_args.kwargs["api_base"] == api_base
    saved = CustomAIModel.no_workspace_objects.get(
        organization=organization, user_model_id=model_name
    )

    # A saved model is checked again on every run.
    runtime_payload = {"model": model_name}
    payload_builder.PayloadBuilder._add_api_key(
        runtime_payload, provider, saved.actual_json
    )
    assert runtime_payload["api_base"] == api_base


def _raise_gaierror(host, port, *args, **kwargs):
    raise socket.gaierror(socket.EAI_NONAME, "not known")


@pytest.mark.parametrize(
    "provider,endpoint_field,api_base",
    [
        ("openai", "api_base", PUBLIC_OPENAI_BASE),
        ("openai", "apiBase", PUBLIC_OPENAI_BASE),
        ("azure", "api_base", PUBLIC_AZURE_BASE),
        ("azure", "azure_endpoint", PUBLIC_AZURE_BASE),
        ("azure_ai", "api_base", PUBLIC_FOUNDRY_BASE),
    ],
    ids=[
        "openai-api-base",
        "openai-camel-base",
        "azure-api-base",
        "azure-endpoint",
        "azure-ai-foundry",
    ],
)
def test_unresolvable_host_passes_save_check_but_is_refused_per_call(
    monkeypatch, provider, endpoint_field, api_base
):
    monkeypatch.setattr("tfc.utils.ssrf_guard.socket.getaddrinfo", _raise_gaierror)

    save_config = (
        {"api_key": "synthetic-key", "api_base": api_base}
        if provider.startswith("azure")
        else {"key": "synthetic-key", endpoint_field: api_base}
    )
    assert custom_model_credential_error(provider, save_config) is None

    payload = {
        "model": "custom-test-model",
        "api_key": "synthetic-key",
        endpoint_field: api_base,
    }
    if provider == "azure" and endpoint_field == "azure_endpoint":
        payload["api_base"] = api_base
    with pytest.raises(CustomModelCredentialError) as raised:
        check_litellm_payload_credentials(payload, provider, org_credential=True)
    assert str(raised.value) == API_BASE_NOT_ALLOWED

    if endpoint_field == "api_base" and provider in ("openai", "azure"):
        runtime_payload = {"model": "custom-test-model"}
        with pytest.raises(CustomModelCredentialError) as builder_raised:
            payload_builder.PayloadBuilder._add_api_key(
                runtime_payload, provider, _provider_config(provider, api_base)
            )
        assert str(builder_raised.value) == API_BASE_NOT_ALLOWED


@pytest.mark.django_db
@pytest.mark.parametrize("provider", ["openai", "azure"])
def test_create_refuses_unresolvable_api_base_without_calling_litellm(
    jwt_client, organization, mock_completion, monkeypatch, provider
):
    monkeypatch.setattr("tfc.utils.ssrf_guard.socket.getaddrinfo", _raise_gaierror)
    api_base = PUBLIC_AZURE_BASE if provider == "azure" else PUBLIC_OPENAI_BASE

    response = jwt_client.post(
        CREATE_URL,
        _create_payload(provider, api_base, f"unresolvable-{provider}"),
        format="json",
    )

    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.data
    assert response.data["message"] == API_BASE_NOT_ALLOWED
    mock_completion.assert_not_called()
    assert not CustomAIModel.no_workspace_objects.filter(
        organization=organization, user_model_id=f"unresolvable-{provider}"
    ).exists()


def _create_payload_for_mode(mode: str, model_name: str) -> dict[str, object]:
    if mode == "azure_foundry":
        return {
            "model_provider": "azure",
            "model_name": model_name,
            "input_token_cost": 0.0,
            "output_token_cost": 0.0,
            "config_json": {
                "api_key": "synthetic-azure-key",
                "api_base": PUBLIC_FOUNDRY_BASE,
                "azure_endpoint_type": "foundry",
            },
        }
    api_base = PUBLIC_AZURE_BASE if mode == "azure" else PUBLIC_OPENAI_BASE
    return _create_payload(mode, api_base, model_name)


@pytest.mark.django_db
@pytest.mark.parametrize("mode", ["openai", "azure", "azure_foundry"])
def test_create_connect_layer_blocks_dns_rebind_and_pins_approved_ip(
    jwt_client, organization, monkeypatch, mode
):
    connects: list[tuple[str, int]] = []

    def spy_connect_tcp(self, host, port, **kwargs):
        connects.append((host, port))
        raise _Connected(host)

    monkeypatch.setattr(httpcore.SyncBackend, "connect_tcp", spy_connect_tcp)

    current_ips = [PUBLIC_IP]
    monkeypatch.setattr(
        "tfc.utils.ssrf_guard.socket.getaddrinfo",
        lambda host, port, *args, **kwargs: _addrinfo(*current_ips),
    )

    # Flip DNS in the exact check-to-connect window after the per-call check
    # succeeds, without mocking litellm.completion.
    real_check = model_hub_utils.check_litellm_payload_credentials

    def rebind_after_check(*args, **kwargs):
        real_check(*args, **kwargs)
        current_ips[:] = ["169.254.169.254"]

    monkeypatch.setattr(
        model_hub_utils, "check_litellm_payload_credentials", rebind_after_check
    )

    rebind_response = jwt_client.post(
        CREATE_URL,
        _create_payload_for_mode(mode, f"connect-rebind-{mode}"),
        format="json",
    )

    assert rebind_response.status_code == status.HTTP_400_BAD_REQUEST
    assert rebind_response.data["message"] == MODEL_VALIDATION_FAILED
    assert connects == []
    assert "169.254.169.254" not in rebind_response.content.decode("utf-8", "replace")
    assert not CustomAIModel.no_workspace_objects.filter(
        organization=organization, user_model_id=f"connect-rebind-{mode}"
    ).exists()

    # When DNS stays public, the real LiteLLM client connects only to the
    # literal checked IP address rather than re-resolving the hostname.
    monkeypatch.setattr(
        model_hub_utils, "check_litellm_payload_credentials", real_check
    )
    current_ips[:] = [PUBLIC_IP]
    connects.clear()

    pinned_response = jwt_client.post(
        CREATE_URL,
        _create_payload_for_mode(mode, f"connect-pinned-{mode}"),
        format="json",
    )

    assert pinned_response.status_code == status.HTTP_400_BAD_REQUEST
    assert pinned_response.data["message"] == MODEL_VALIDATION_FAILED
    assert connects and set(connects) == {(PUBLIC_IP, 443)}


@pytest.mark.parametrize("mode", ["openai", "azure", "azure_foundry"])
def test_async_llm_handler_connect_layer_blocks_dns_rebind_and_pins_ip(
    monkeypatch, mode
):
    connects: list[tuple[str, int]] = []

    async def spy_async_connect_tcp(self, host, port, **kwargs):
        connects.append((host, port))
        raise _Connected(host)

    def spy_sync_connect_tcp(self, host, port, **kwargs):
        connects.append((host, port))
        raise _Connected(host)

    monkeypatch.setattr(httpcore.AnyIOBackend, "connect_tcp", spy_async_connect_tcp)
    monkeypatch.setattr(httpcore.SyncBackend, "connect_tcp", spy_sync_connect_tcp)

    current_ips = [PUBLIC_IP]
    monkeypatch.setattr(
        "tfc.utils.ssrf_guard.socket.getaddrinfo",
        lambda host, port, *args, **kwargs: _addrinfo(*current_ips),
    )

    if mode == "azure_foundry":
        provider = "azure"
        api_key: dict[str, str] = {
            "api_key": "synthetic-azure-key",
            "api_base": PUBLIC_FOUNDRY_BASE,
            "azure_endpoint_type": "foundry",
        }
    elif mode == "azure":
        provider = "azure"
        api_key = _provider_config("azure", PUBLIC_AZURE_BASE)
    else:
        provider = "openai"
        api_key = _provider_config("openai", PUBLIC_OPENAI_BASE)

    context = ModelHandlerContext(
        model="custom-async-model",
        messages=[{"role": "user", "content": "Hello"}],
        organization_id="synthetic-org",
        api_key=api_key,
        provider=provider,
    )
    payload = payload_builder.PayloadBuilder.build_llm_payload(
        context, provider, api_key, custom_goes_to_http=True
    )
    handler = LLMHandler(context)

    # DNS rebinds to metadata between payload check and async TCP connect.
    current_ips[:] = ["169.254.169.254"]
    with pytest.raises(Exception, match=r".+"):
        asyncio.run(handler._regular_execution_async(dict(payload), 0.0))
    assert connects == []

    # DNS stays public: async connect targets only the literal pinned IP.
    current_ips[:] = [PUBLIC_IP]
    with pytest.raises(Exception, match=r".+"):
        asyncio.run(handler._regular_execution_async(dict(payload), 0.0))
    assert connects and set(connects) == {(PUBLIC_IP, 443)}


@pytest.mark.parametrize("mode", ["openai", "azure_foundry"])
def test_guarded_client_ignores_env_proxy_and_refuses_redirects(
    monkeypatch, settings, mode
):
    settings.CLOUD_DEPLOYMENT = "US"
    connects: list[tuple[str, int]] = []
    redirect_payload = (
        b"HTTP/1.1 302 Found\r\n"
        b"Location: http://169.254.169.254/latest/meta-data/\r\n"
        b"Content-Length: 0\r\n\r\n"
    )

    def spy_connect_tcp(self, host, port, **kwargs):
        connects.append((host, port))
        return _OneResponseStream(redirect_payload)

    monkeypatch.setattr(httpcore.SyncBackend, "connect_tcp", spy_connect_tcp)
    monkeypatch.setattr(
        "tfc.utils.ssrf_guard.socket.getaddrinfo",
        lambda host, port, *args, **kwargs: _addrinfo(PUBLIC_IP),
    )
    monkeypatch.setenv("HTTP_PROXY", "http://10.0.0.1:3128")
    monkeypatch.setenv("HTTPS_PROXY", "http://10.0.0.1:3128")

    if mode == "azure_foundry":
        kwargs: dict[str, object] = {
            "model": "azure_ai/custom-model",
            "messages": [{"role": "user", "content": "hi"}],
            "custom_llm_provider": "azure_ai",
            "api_key": "synthetic-key",
            "api_base": "http://public-resource.services.ai.azure.com",
        }
        provider = "azure"
    else:
        kwargs = {
            "model": "openai/custom-model",
            "messages": [{"role": "user", "content": "hi"}],
            "api_key": "synthetic-key",
            "api_base": "http://public-openai.example.com/v1",
        }
        provider = "openai"

    with pytest.raises((OpenAIError, httpx.HTTPError)):
        model_hub_utils._validated_completion(provider, **kwargs)

    # Proxy env vars were ignored and the 302 redirect to IMDS was not followed.
    assert connects == [(PUBLIC_IP, 80)]


@pytest.mark.parametrize(
    "provider,operation,model,message",
    [
        (
            "azure",
            "image_generation",
            "dall-e-3",
            AZURE_IMAGE_API_BASE_NOT_ALLOWED,
        ),
        (
            "azure_ai",
            "image_generation",
            "dall-e-3",
            AZURE_IMAGE_API_BASE_NOT_ALLOWED,
        ),
        ("azure_ai", "completion", "azure_ai/agents/agent-1", API_BASE_NOT_ALLOWED),
        ("azure", "speech", "speech/en-US-JennyNeural", API_BASE_NOT_ALLOWED),
        ("cohere", "completion", "command-r", API_BASE_NOT_ALLOWED),
        ("vllm", "completion", "llama-3", API_BASE_NOT_ALLOWED),
        ("aiohttp_openai", "completion", "gpt-4o", API_BASE_NOT_ALLOWED),
    ],
)
def test_guarded_client_refuses_unguarded_litellm_provider_paths_with_custom_base(
    provider, operation, model, message
):
    payload = {
        "model": model,
        "custom_llm_provider": provider,
        "api_key": "synthetic-key",
        "api_base": PUBLIC_OPENAI_BASE,
    }
    with (
        pytest.raises(CustomModelCredentialError) as raised,
        guarded_litellm_client(payload, provider=provider, operation=operation),
    ):
        pass
    assert str(raised.value) == message

    # Calls without a custom base URL do not inject a client.
    plain_payload = {
        "model": model,
        "custom_llm_provider": provider,
        "api_key": "synthetic-key",
    }
    with guarded_litellm_client(
        plain_payload, provider=provider, operation=operation
    ) as client_kwargs:
        assert client_kwargs == {}


def _image_guard_kwargs(provider, api_base, *, is_async):
    """What the guard hands LiteLLM for an image call to ``api_base``."""
    payload = {
        "model": "dall-e-3",
        "custom_llm_provider": provider,
        "api_key": "synthetic-key",
        "api_base": api_base,
    }
    options = {"provider": provider, "operation": "image_generation"}
    if not is_async:
        with guarded_litellm_client(payload, **options) as client_kwargs:
            return client_kwargs

    async def enter():
        async with async_guarded_litellm_client(payload, **options) as client_kwargs:
            return client_kwargs

    return asyncio.run(enter())


@pytest.mark.parametrize("is_async", [False, True], ids=["sync", "async"])
@pytest.mark.parametrize("provider", ["azure", "azure_ai"])
@pytest.mark.parametrize(
    "api_base",
    [
        "https://res-1.openai.azure.com",
        "https://res-1.cognitiveservices.azure.com/",
        "https://res-1.services.ai.azure.com/api/projects/p",
        "https://res-1.openai.azure.us",
        "https://res-1.cognitiveservices.azure.us",
        "https://res-1.openai.azure.cn",
        "https://res-1.cognitiveservices.azure.cn",
        "https://res-1.openai.azure.com:443/openai/deployments/d",
        "https://res-1.openai.azure.com?api-version=2024-06-01",
        "https://Res-1.OpenAI.Azure.com",
    ],
)
def test_azure_image_guard_allows_microsoft_hosts(provider, api_base, is_async):
    assert _image_guard_kwargs(provider, api_base, is_async=is_async) == {}


@pytest.mark.parametrize("is_async", [False, True], ids=["sync", "async"])
@pytest.mark.parametrize("provider", ["azure", "azure_ai"])
@pytest.mark.parametrize(
    "api_base",
    [
        "https://openai.azure.com.evil.test",
        "https://res-1.openai.azure.com.evil.test",
        "https://evilopenai.azure.com",
        "https://EVILOPENAI.AZURE.COM",
        "https://openai.azure.com",
        "https://.openai.azure.com",
        "https://res-1.openai.azure.com.",
        "https://user:pass@res-1.openai.azure.com",
        "https://res-1.openai.azure.com@evil.test",
        "https://res-1.openai.azure.com:443@evil.test",
        "https://res-1.openai.azure.com:8443",
        "https://res-1.openai.azure.com:4430",
        "http://res-1.openai.azure.com",
        "https://evil.test/.openai.azure.com",
        "https://evil.test?x=.openai.azure.com",
        "https://evil.test#.openai.azure.com",
        "https://evil.test\\.openai.azure.com",
        "https://res-1.cognitive\u017fervices.azure.com",
        "https://res-1.azure-api.net",
    ],
)
def test_azure_image_guard_refuses_look_alike_hosts(provider, api_base, is_async):
    with pytest.raises(CustomModelCredentialError) as raised:
        _image_guard_kwargs(provider, api_base, is_async=is_async)
    assert str(raised.value) == AZURE_IMAGE_API_BASE_NOT_ALLOWED


def _run_image(entry, api_base):
    api_key = _provider_config("azure", api_base)
    messages = [{"role": "user", "content": "Draw a lighthouse"}]
    if entry == "run_prompt":
        prompt = RunPrompt(
            model="dall-e-3",
            messages=messages,
            organization_id="synthetic-org",
            output_format="image",
            temperature=None,
            frequency_penalty=None,
            presence_penalty=None,
            max_tokens=None,
            top_p=None,
            response_format=None,
            tool_choice=None,
            tools=None,
        )
        return prompt._image_generation_response(0.0, api_key, "azure")
    handler = ImageHandler(
        ModelHandlerContext(
            model="dall-e-3",
            messages=messages,
            organization_id="synthetic-org",
            api_key=api_key,
            provider="azure",
        )
    )
    if entry == "handler_async":
        return asyncio.run(handler.execute_async())
    return handler.execute_sync()


@pytest.fixture
def image_call(monkeypatch):
    # Stops right after the provider call; its arguments and the policy of the
    # clients LiteLLM would build during it are what matter here.
    def stop(**kwargs):
        generate.client_policy = model_endpoints._scope_policy()
        raise RuntimeError("provider called")

    generate = Mock(side_effect=stop)
    monkeypatch.setattr(litellm, "image_generation", generate)
    return generate


@pytest.fixture
def resolve_to(monkeypatch):
    def set_address(ip):
        monkeypatch.setattr(
            "tfc.utils.ssrf_guard.socket.getaddrinfo",
            lambda host, port, *args, **kwargs: _addrinfo(ip),
        )

    return set_address


IMAGE_ENTRIES = ("handler_sync", "handler_async", "run_prompt")


@pytest.mark.parametrize("entry", IMAGE_ENTRIES)
@pytest.mark.parametrize("api_base", [PUBLIC_AZURE_BASE, PUBLIC_FOUNDRY_BASE])
def test_azure_image_run_sends_the_saved_base(image_call, resolve_to, entry, api_base):
    resolve_to(PUBLIC_IP)

    with pytest.raises(RuntimeError, match="provider called"):
        _run_image(entry, api_base)

    image_call.assert_called_once()
    kwargs = image_call.call_args.kwargs
    assert kwargs["api_base"] == api_base
    assert kwargs["api_key"] == "synthetic-azure-key"
    assert kwargs["custom_llm_provider"] == "azure"
    assert "client" not in kwargs
    assert image_call.client_policy is EndpointPolicy.PUBLIC_ONLY
    assert model_endpoints._scope_policy() is None


class _TlsResponseStream(_OneResponseStream):
    def start_tls(self, ssl_context, server_hostname=None, timeout=None):
        return self


@pytest.mark.parametrize("entry", IMAGE_ENTRIES)
def test_azure_image_run_does_not_follow_a_redirect(monkeypatch, resolve_to, entry):
    connects: list[tuple[str, int]] = []

    def spy_connect_tcp(self, host, port, **kwargs):
        connects.append((host, port))
        return _TlsResponseStream(
            b"HTTP/1.1 302 Found\r\n"
            b"Location: https://evil.test:8443/\r\n"
            b"Content-Length: 0\r\n\r\n"
        )

    monkeypatch.setattr(httpcore.SyncBackend, "connect_tcp", spy_connect_tcp)
    for name in ("HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.delenv(name, raising=False)
    resolve_to(PUBLIC_IP)

    # The real LiteLLM call: only the connection itself is a stand-in.
    with pytest.raises(Exception, match=r".+"):
        _run_image(entry, PUBLIC_AZURE_BASE)

    assert connects and set(connects) == {(PUBLIC_IP, 443)}


@pytest.mark.parametrize("entry", IMAGE_ENTRIES)
@pytest.mark.parametrize(
    "api_base,message",
    [
        ("https://openai.azure.com.evil.test", AZURE_IMAGE_API_BASE_NOT_ALLOWED),
        ("https://evilopenai.azure.com", AZURE_IMAGE_API_BASE_NOT_ALLOWED),
        (f"{PUBLIC_AZURE_BASE}:8443", AZURE_IMAGE_API_BASE_NOT_ALLOWED),
        (
            "http://public-resource.openai.azure.com",
            AZURE_IMAGE_API_BASE_NOT_ALLOWED,
        ),
        (
            "https://user:pass@public-resource.openai.azure.com",
            AZURE_CREDENTIALS_REQUIRED,
        ),
    ],
    ids=["suffix-of-other-domain", "no-dot", "other-port", "http", "userinfo"],
)
def test_azure_image_run_never_sends_to_a_look_alike(
    image_call, resolve_to, entry, api_base, message
):
    resolve_to(PUBLIC_IP)

    with pytest.raises(CustomModelCredentialError) as raised:
        _run_image(entry, api_base)

    assert str(raised.value) == message
    image_call.assert_not_called()


@pytest.mark.parametrize("entry", IMAGE_ENTRIES)
def test_azure_image_run_checks_the_address_of_a_microsoft_host(
    image_call, resolve_to, entry
):
    resolve_to("10.0.0.8")

    with pytest.raises(CustomModelCredentialError) as raised:
        _run_image(entry, PUBLIC_AZURE_BASE)

    assert str(raised.value) == API_BASE_NOT_ALLOWED
    image_call.assert_not_called()


@pytest.fixture
def self_hosted(monkeypatch, settings):
    monkeypatch.delenv("CLOUD_DEPLOYMENT", raising=False)
    settings.CLOUD_DEPLOYMENT = ""
    monkeypatch.delenv(DENY_PRIVATE_MODEL_ENDPOINTS_ENV)


@pytest.mark.parametrize("entry", IMAGE_ENTRIES)
@pytest.mark.parametrize(
    "api_base", ["http://10.0.0.5:8080", "https://images.example.com"]
)
def test_self_hosted_azure_image_run_sends_to_its_own_base(
    self_hosted, image_call, resolve_to, entry, api_base
):
    resolve_to("172.18.0.5")

    with pytest.raises(RuntimeError, match="provider called"):
        _run_image(entry, api_base)

    assert image_call.call_args.kwargs["api_base"] == api_base
    assert image_call.client_policy is None


@pytest.mark.parametrize("entry", IMAGE_ENTRIES)
@pytest.mark.parametrize(
    "api_base,resolved_ip",
    [
        ("http://127.0.0.1:8080", PUBLIC_IP),
        ("http://localhost:8080", PUBLIC_IP),
        ("http://169.254.10.10", PUBLIC_IP),
        ("http://metadata.google.internal", PUBLIC_IP),
        ("https://images.example.com", "127.0.0.1"),
        ("https://images.example.com", "169.254.169.254"),
    ],
)
def test_self_hosted_azure_image_run_refuses_loopback_and_metadata(
    self_hosted, image_call, resolve_to, entry, api_base, resolved_ip
):
    resolve_to(resolved_ip)

    with pytest.raises(CustomModelCredentialError) as raised:
        _run_image(entry, api_base)

    assert str(raised.value) == API_BASE_NOT_ALLOWED
    image_call.assert_not_called()


# A self-hosted install whose operator set a corporate proxy
# (HTTP_PROXY / HTTPS_PROXY, Helm's global.proxy).
OPERATOR_PROXY = ("10.0.0.1", 3128)
PROXIED_CALLS = {
    "openai": ("openai", {"model": "openai/m", "api_base": PUBLIC_OPENAI_BASE}),
    "azure": (
        "azure",
        {
            "model": "azure/m",
            "api_base": PUBLIC_AZURE_BASE,
            "api_version": "2024-06-01",
        },
    ),
    "azure_foundry": (
        "azure",
        {
            "model": "azure_ai/m",
            "custom_llm_provider": "azure_ai",
            "api_base": PUBLIC_FOUNDRY_BASE,
        },
    ),
}


def _proxied_call(mode: str) -> tuple[str, dict[str, object]]:
    provider, fields = PROXIED_CALLS[mode]
    return provider, {
        "messages": [{"role": "user", "content": "hi"}],
        "api_key": "synthetic-key",
        **fields,
    }


@pytest.fixture
def operator_proxy(self_hosted, monkeypatch):
    """The addresses connected to, with the proxy set and no outside name
    resolving here, as in a cluster that reaches the internet only that way."""
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY"):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.lower(), raising=False)
    monkeypatch.setenv("HTTP_PROXY", "http://10.0.0.1:3128")
    monkeypatch.setenv("HTTPS_PROXY", "http://10.0.0.1:3128")
    monkeypatch.setattr("tfc.utils.ssrf_guard.socket.getaddrinfo", _raise_gaierror)
    connects: list[tuple[str, int]] = []

    def connect_tcp(self, host, port, **kwargs):
        connects.append((host, port))
        raise _Connected(host)

    async def async_connect_tcp(self, host, port, **kwargs):
        connect_tcp(self, host, port)

    monkeypatch.setattr(httpcore.SyncBackend, "connect_tcp", connect_tcp)
    monkeypatch.setattr(httpcore.AnyIOBackend, "connect_tcp", async_connect_tcp)
    return connects


@pytest.mark.parametrize("mode", list(PROXIED_CALLS))
def test_self_hosted_model_call_goes_through_the_operators_proxy(operator_proxy, mode):
    provider, kwargs = _proxied_call(mode)

    with pytest.raises(Exception, match=r".+") as raised:
        model_hub_utils._validated_completion(provider, **kwargs)

    assert not isinstance(raised.value, CustomModelCredentialError)
    assert set(operator_proxy) == {OPERATOR_PROXY}


@pytest.mark.parametrize("mode", list(PROXIED_CALLS))
def test_self_hosted_async_model_call_goes_through_the_operators_proxy(
    operator_proxy, mode
):
    provider, kwargs = _proxied_call(mode)
    check_litellm_payload_credentials(kwargs, provider, org_credential=True)

    async def call():
        async with async_guarded_litellm_client(kwargs, provider=provider) as client:
            await litellm.acompletion(**kwargs, **client)

    with pytest.raises(Exception, match=r".+"):
        asyncio.run(call())

    assert set(operator_proxy) == {OPERATOR_PROXY}


def test_no_proxy_host_is_connected_to_directly(
    operator_proxy, monkeypatch, resolve_to
):
    monkeypatch.setenv("NO_PROXY", "public-openai.example.com")
    resolve_to(PUBLIC_IP)
    provider, kwargs = _proxied_call("openai")

    with pytest.raises(Exception, match=r".+"):
        model_hub_utils._validated_completion(provider, **kwargs)

    assert set(operator_proxy) == {(PUBLIC_IP, 443)}


def test_the_proxy_serves_only_the_endpoints_own_host(operator_proxy, resolve_to):
    provider, kwargs = _proxied_call("openai")

    with guarded_litellm_client(kwargs, provider=provider) as client_kwargs:
        http_client = client_kwargs["client"]._client
        with pytest.raises(SsrfBlocked):
            http_client.get("http://169.254.169.254/latest/meta-data/")
        resolve_to("127.0.0.1")
        with pytest.raises(SsrfBlocked):
            http_client.get("https://elsewhere.example.com/v1/models")

    assert operator_proxy == []


@pytest.mark.parametrize("resolved_ip", ["127.0.0.1", "169.254.169.254"])
def test_a_name_moved_to_a_refused_address_after_the_check_gets_no_proxy(
    operator_proxy, resolve_to, resolved_ip
):
    provider, kwargs = _proxied_call("openai")
    check_litellm_payload_credentials(kwargs, provider, org_credential=True)
    resolve_to(resolved_ip)

    with guarded_litellm_client(kwargs, provider=provider) as client_kwargs:
        with pytest.raises(SsrfBlocked):
            client_kwargs["client"]._client.get(f"{PUBLIC_OPENAI_BASE}/models")

    assert operator_proxy == []


@pytest.mark.parametrize(
    "api_base,resolved_ip",
    [
        ("http://127.0.0.1:8080/v1", None),
        ("http://localhost:8080/v1", None),
        ("http://169.254.169.254/latest", None),
        ("http://metadata.google.internal/v1", None),
        (PUBLIC_OPENAI_BASE, "127.0.0.1"),
        (PUBLIC_OPENAI_BASE, "169.254.169.254"),
    ],
)
def test_the_proxy_does_not_open_loopback_or_metadata(
    operator_proxy, resolve_to, api_base, resolved_ip
):
    if resolved_ip:
        resolve_to(resolved_ip)
    provider, kwargs = _proxied_call("openai")

    with pytest.raises(CustomModelCredentialError) as raised:
        model_hub_utils._validated_completion(
            provider, **{**kwargs, "api_base": api_base}
        )

    assert str(raised.value) == API_BASE_NOT_ALLOWED
    assert operator_proxy == []


def test_public_only_install_still_checks_the_name_behind_a_proxy(
    operator_proxy, monkeypatch, resolve_to
):
    """With private endpoints denied, the name must resolve here to public
    addresses, since the proxy's own lookup cannot be checked."""
    monkeypatch.setenv(DENY_PRIVATE_MODEL_ENDPOINTS_ENV, "true")
    provider, kwargs = _proxied_call("openai")
    with pytest.raises(CustomModelCredentialError):
        model_hub_utils._validated_completion(provider, **kwargs)
    resolve_to("10.0.0.5")
    with pytest.raises(CustomModelCredentialError):
        model_hub_utils._validated_completion(provider, **kwargs)
    assert operator_proxy == []

    resolve_to(PUBLIC_IP)
    with pytest.raises(Exception, match=r".+"):
        model_hub_utils._validated_completion(provider, **kwargs)
    assert set(operator_proxy) == {OPERATOR_PROXY}


@pytest.mark.django_db
@pytest.mark.parametrize("provider", ["openai", "azure"])
def test_edit_masks_upstream_validation_error_with_shared_constant(
    jwt_client, organization, workspace, user, monkeypatch, provider
):
    monkeypatch.setattr(
        "tfc.utils.ssrf_guard.socket.getaddrinfo",
        lambda host, port, *args, **kwargs: _addrinfo(PUBLIC_IP),
    )
    initial_base = PUBLIC_AZURE_BASE if provider == "azure" else PUBLIC_OPENAI_BASE
    initial_config = _provider_config(provider, initial_base)
    saved = CustomAIModel.objects.create(
        user_model_id=f"edit-masked-{provider}",
        provider=provider,
        input_token_cost=0.0,
        output_token_cost=0.0,
        organization=organization,
        workspace=workspace,
        user=user,
        key_config=initial_config,
    )

    leaked_marker = "internal-edit-banner-secret-xyz"
    monkeypatch.setattr(
        "model_hub.utils.utils.litellm.completion",
        Mock(side_effect=RuntimeError(f"litellm.APIConnectionError: {leaked_marker}")),
    )
    response = jwt_client.patch(
        EDIT_URL,
        {"id": str(saved.id), "config_json": initial_config},
        format="json",
    )

    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.data
    assert response.data["message"] == MODEL_VALIDATION_FAILED
    assert leaked_marker not in response.content.decode("utf-8", errors="replace")

    monkeypatch.setattr(
        "model_hub.views.custom_model.validate_model_working",
        Mock(side_effect=RuntimeError(leaked_marker)),
    )
    exc_response = jwt_client.patch(
        EDIT_URL,
        {"id": str(saved.id), "config_json": initial_config},
        format="json",
    )

    assert exc_response.status_code == status.HTTP_400_BAD_REQUEST, exc_response.data
    assert exc_response.data["message"] == MODEL_VALIDATION_FAILED
    assert leaked_marker not in exc_response.content.decode("utf-8", errors="replace")
