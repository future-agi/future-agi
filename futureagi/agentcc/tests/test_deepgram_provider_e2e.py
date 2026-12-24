"""End-to-end Django lifecycle tests for the Deepgram gateway provider."""

from http import HTTPStatus
from unittest.mock import MagicMock, patch

import pytest
import requests as http_requests

from agentcc.contracts.gateway_admin import OrgConfig as GatewayOrgConfig
from agentcc.models.provider_credential import AgentccProviderCredential
from agentcc.services.config_push import (
    clear_last_bulk_sync,
    remember_last_bulk_sync,
    rendered_org_payload,
)

pytestmark = [pytest.mark.integration, pytest.mark.api]

_DEEPGRAM_PROVIDER = "deepgram"
_DEEPGRAM_API_FORMAT = "deepgram"
_DEEPGRAM_BASE_URL = "https://api.deepgram.com"
_FETCH_MODELS_URL = "/agentcc/provider-credentials/fetch_models/"
_UPDATE_PROVIDER_URL = "/agentcc/gateways/default/update-provider/"
_GATEWAY_CONFIG_URL = "/agentcc/gateways/default/config/"
_VALID_KEY = "dg-synthetic-valid-key-0001"
_INVALID_KEY = "dg-synthetic-invalid-key-0002"
_USAGE_ONLY_KEY = "dg-synthetic-usage-only-key-0003"
_SELECTED_MODELS = ["nova-3-general", "aura-2"]
_DEEPGRAM_CATALOGUE = {
    "stt": [
        {"canonical_name": "nova-3-general", "batch": True},
        {"canonical_name": "nova-3-general", "batch": True},
        {"canonical_name": "nova-3", "batch": True},
        {"canonical_name": "nova-3-streaming-only", "batch": False},
    ],
    "tts": [
        {"architecture": "aura-2", "canonical_name": "aura-2-thalia-en"},
        {"architecture": "aura-2", "canonical_name": "aura-2-apollo-en"},
        {"architecture": "aura", "canonical_name": "aura-asteria-en"},
    ],
}
_EXPECTED_DISCOVERED_MODELS = ["aura", "aura-2", "nova-3", "nova-3-general"]


def _build_deepgram_session(recorded_calls, *, valid_key, forbidden_key=None):
    session = MagicMock()

    def handle_get(url, *, headers=None, timeout=None):
        recorded_calls.append(
            {"url": url, "headers": headers or {}, "timeout": timeout}
        )
        auth_header = (headers or {}).get("Authorization", "")
        if url.endswith("/v1/projects"):
            if forbidden_key and auth_header == f"Token {forbidden_key}":
                forbidden = MagicMock(status_code=HTTPStatus.FORBIDDEN)
                forbidden.raise_for_status.side_effect = http_requests.HTTPError(
                    "403 Forbidden", response=forbidden
                )
                return forbidden
            if auth_header != f"Token {valid_key}":
                unauthorized = MagicMock(status_code=HTTPStatus.UNAUTHORIZED)
                unauthorized.raise_for_status.side_effect = http_requests.HTTPError(
                    "401 Unauthorized", response=unauthorized
                )
                return unauthorized
            projects_ok = MagicMock(status_code=HTTPStatus.OK)
            projects_ok.json.return_value = {"projects": [{"project_id": "proj-1"}]}
            return projects_ok
        if url.endswith("/v1/models"):
            models_ok = MagicMock(status_code=HTTPStatus.OK)
            models_ok.json.return_value = _DEEPGRAM_CATALOGUE
            return models_ok
        raise AssertionError(f"Unexpected Deepgram discovery URL: {url}")

    session.get.side_effect = handle_get
    return session


def test_deepgram_provider_lifecycle_discovery_save_config_push_and_edit_rediscovery(
    auth_client, organization, provider_dns
):
    provider_dns({"api.deepgram.com": ["93.184.216.34"]})
    recorded_calls = []
    session = _build_deepgram_session(recorded_calls, valid_key=_VALID_KEY)
    gateway_client = MagicMock()
    health_client = MagicMock()
    health_client.health_check.return_value = {"status": "ok"}

    with (
        patch(
            "agentcc.views.provider_credential.build_ssrf_safe_session",
            return_value=session,
        ),
        patch(
            "agentcc.services.config_push.get_gateway_client",
            return_value=gateway_client,
        ),
        patch(
            "agentcc.views.gateway.get_gateway_client",
            return_value=health_client,
        ),
    ):
        invalid_response = auth_client.post(
            _FETCH_MODELS_URL,
            {
                "api_key": _INVALID_KEY,
                "base_url": _DEEPGRAM_BASE_URL,
                "api_format": _DEEPGRAM_API_FORMAT,
            },
            format="json",
        )
        assert invalid_response.status_code == 200, invalid_response.json()
        assert invalid_response.json()["result"] == {
            "models": [],
            "error": "Failed to fetch models from provider",
            "code": "provider_authentication_failed",
        }
        assert _INVALID_KEY not in invalid_response.content.decode()
        assert [call["url"] for call in recorded_calls] == [
            f"{_DEEPGRAM_BASE_URL}/v1/projects"
        ]
        assert recorded_calls[0]["headers"] == {
            "Authorization": f"Token {_INVALID_KEY}"
        }

        recorded_calls.clear()
        valid_response = auth_client.post(
            _FETCH_MODELS_URL,
            {
                "api_key": _VALID_KEY,
                "base_url": _DEEPGRAM_BASE_URL,
                "api_format": _DEEPGRAM_API_FORMAT,
            },
            format="json",
        )
        assert valid_response.status_code == 200, valid_response.json()
        assert valid_response.json()["result"] == {
            "models": _EXPECTED_DISCOVERED_MODELS
        }
        assert _VALID_KEY not in valid_response.content.decode()
        assert [call["url"] for call in recorded_calls] == [
            f"{_DEEPGRAM_BASE_URL}/v1/projects",
            f"{_DEEPGRAM_BASE_URL}/v1/models",
        ]
        assert all(
            call["headers"] == {"Authorization": f"Token {_VALID_KEY}"}
            for call in recorded_calls
        )

        remember_last_bulk_sync([organization.id])
        try:
            save_response = auth_client.post(
                _UPDATE_PROVIDER_URL,
                {
                    "name": _DEEPGRAM_PROVIDER,
                    "config": {
                        "base_url": _DEEPGRAM_BASE_URL,
                        "api_format": _DEEPGRAM_API_FORMAT,
                        "api_key": _VALID_KEY,
                        "models": _SELECTED_MODELS,
                        "default_timeout": 60,
                        "max_concurrent": 100,
                        "conn_pool_size": 100,
                    },
                },
                format="json",
            )
        finally:
            clear_last_bulk_sync()
        assert save_response.status_code == 200, save_response.json()
        assert save_response.json()["result"]["gateway_synced"] is True
        assert _VALID_KEY not in save_response.content.decode()

        gateway_client.set_org_config.assert_called_once()
        pushed_org_id, pushed_payload = gateway_client.set_org_config.call_args.args
        assert pushed_org_id == str(organization.id)
        pushed_deepgram = pushed_payload["providers"][_DEEPGRAM_PROVIDER]
        assert pushed_deepgram == {
            "api_key": _VALID_KEY,
            "base_url": _DEEPGRAM_BASE_URL,
            "api_format": _DEEPGRAM_API_FORMAT,
            "models": _SELECTED_MODELS,
            "enabled": True,
            "timeout": 60,
            "max_concurrent": 100,
            "conn_pool_size": 100,
        }
        assert "api_path_prefix" not in pushed_deepgram
        GatewayOrgConfig.model_validate(pushed_payload)
        assert len(rendered_org_payload(pushed_payload)) > 0

        config_response = auth_client.get(_GATEWAY_CONFIG_URL)
        assert config_response.status_code == 200, config_response.json()
        stored_deepgram = config_response.json()["result"]["providers"][
            _DEEPGRAM_PROVIDER
        ]
        assert stored_deepgram["api_format"] == _DEEPGRAM_API_FORMAT
        assert stored_deepgram["base_url"] == _DEEPGRAM_BASE_URL
        assert stored_deepgram["models"] == _SELECTED_MODELS
        assert _VALID_KEY not in config_response.content.decode()

        recorded_calls.clear()
        edit_response = auth_client.post(
            _FETCH_MODELS_URL,
            {
                "provider_name": _DEEPGRAM_PROVIDER,
                "base_url": _DEEPGRAM_BASE_URL,
                "api_format": _DEEPGRAM_API_FORMAT,
            },
            format="json",
        )
        assert edit_response.status_code == 200, edit_response.json()
        assert edit_response.json()["result"] == {"models": _EXPECTED_DISCOVERED_MODELS}
        assert _VALID_KEY not in edit_response.content.decode()
        assert [call["url"] for call in recorded_calls] == [
            f"{_DEEPGRAM_BASE_URL}/v1/projects",
            f"{_DEEPGRAM_BASE_URL}/v1/models",
        ]
        assert all(
            call["headers"] == {"Authorization": f"Token {_VALID_KEY}"}
            for call in recorded_calls
        )


def test_deepgram_update_provider_refuses_loopback_base_url(
    auth_client, organization, provider_dns
):
    provider_dns({})
    gateway_client = MagicMock()

    with patch(
        "agentcc.services.config_push.get_gateway_client",
        return_value=gateway_client,
    ):
        response = auth_client.post(
            _UPDATE_PROVIDER_URL,
            {
                "name": _DEEPGRAM_PROVIDER,
                "config": {
                    "base_url": "http://127.0.0.1:8080",
                    "api_format": _DEEPGRAM_API_FORMAT,
                    "api_key": _VALID_KEY,
                    "models": _SELECTED_MODELS,
                },
            },
            format="json",
        )

    assert response.status_code == 400, response.json()
    assert not AgentccProviderCredential.no_workspace_objects.filter(
        organization=organization,
        provider_name=_DEEPGRAM_PROVIDER,
        deleted=False,
    ).exists()
    gateway_client.set_org_config.assert_not_called()


def test_deepgram_fetch_models_accepts_usage_only_key_with_403_on_projects(
    auth_client, provider_dns
):
    provider_dns({"api.deepgram.com": ["93.184.216.34"]})
    recorded_calls = []
    session = _build_deepgram_session(
        recorded_calls, valid_key=_VALID_KEY, forbidden_key=_USAGE_ONLY_KEY
    )

    with patch(
        "agentcc.views.provider_credential.build_ssrf_safe_session",
        return_value=session,
    ):
        forbidden_key_response = auth_client.post(
            _FETCH_MODELS_URL,
            {
                "api_key": _USAGE_ONLY_KEY,
                "base_url": _DEEPGRAM_BASE_URL,
                "api_format": _DEEPGRAM_API_FORMAT,
            },
            format="json",
        )
        assert forbidden_key_response.status_code == 200, forbidden_key_response.json()
        assert forbidden_key_response.json()["result"] == {
            "models": _EXPECTED_DISCOVERED_MODELS
        }
        assert _USAGE_ONLY_KEY not in forbidden_key_response.content.decode()
        assert [call["url"] for call in recorded_calls] == [
            f"{_DEEPGRAM_BASE_URL}/v1/projects",
            f"{_DEEPGRAM_BASE_URL}/v1/models",
        ]

        recorded_calls.clear()
        invalid_key_response = auth_client.post(
            _FETCH_MODELS_URL,
            {
                "api_key": _INVALID_KEY,
                "base_url": _DEEPGRAM_BASE_URL,
                "api_format": _DEEPGRAM_API_FORMAT,
            },
            format="json",
        )
        assert invalid_key_response.status_code == 200, invalid_key_response.json()
        assert invalid_key_response.json()["result"] == {
            "models": [],
            "error": "Failed to fetch models from provider",
            "code": "provider_authentication_failed",
        }
        assert [call["url"] for call in recorded_calls] == [
            f"{_DEEPGRAM_BASE_URL}/v1/projects"
        ]
