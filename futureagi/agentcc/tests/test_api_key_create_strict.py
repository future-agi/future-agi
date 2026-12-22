from datetime import timedelta
from unittest.mock import patch

import pytest
from django.utils import timezone
from rest_framework import status

from agentcc.models import AgentccAPIKey

API_KEYS_URL = "/agentcc/api-keys/"


def _key_count():
    return AgentccAPIKey.no_workspace_objects.count()


def _provisioned(organization, workspace, **fields):
    now = timezone.now()
    key = AgentccAPIKey(
        gateway_key_id="gw-key-strict",
        key_prefix="pk-strict",
        name="strict-key",
        owner="",
        status="active",
        allowed_models=[],
        allowed_providers=[],
        metadata={},
        organization=organization,
        workspace=workspace,
        **fields,
    )
    key.created_at = now
    key.updated_at = now
    return key


@pytest.mark.integration
@pytest.mark.api
class TestAgentccAPIKeyCreateRejectsUnknownFields:
    @pytest.mark.parametrize(
        "extra",
        [
            {"rotates_key_id": "00000000-0000-0000-0000-000000000001"},
            {"revoke_rotated_key": True},
            {
                "rotates_key_id": "00000000-0000-0000-0000-000000000001",
                "revoke_rotated_key": True,
            },
            {"not_a_field": "value"},
        ],
        ids=["rotates_key_id", "revoke_rotated_key", "both", "any_unknown"],
    )
    @patch("agentcc.views.api_key.auth_bridge")
    def test_unknown_field_is_refused_and_no_key_is_created(
        self, mock_bridge, auth_client, extra
    ):
        before = _key_count()

        response = auth_client.post(
            API_KEYS_URL, {"name": "strict-key", **extra}, format="json"
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
        message = response.json()["result"]
        for name in extra:
            assert f"{name}: Unknown field." in message
        mock_bridge.provision_key.assert_not_called()
        assert _key_count() == before

    @patch("agentcc.views.api_key.auth_bridge")
    def test_console_create_body_still_creates_a_key(
        self, mock_bridge, auth_client, organization, workspace
    ):
        mock_bridge.provision_key.return_value = (
            _provisioned(organization, workspace),
            "pk-strict-full-key",
        )

        response = auth_client.post(
            API_KEYS_URL,
            {
                "gateway_id": "default",
                "name": "strict-key",
                "allowed_models": ["gpt-4o-mini"],
                "allowed_providers": ["openai"],
            },
            format="json",
        )

        assert response.status_code == status.HTTP_201_CREATED, response.content
        assert response.json()["result"]["key"] == "pk-strict-full-key"
        kwargs = mock_bridge.provision_key.call_args.kwargs
        assert kwargs["models"] == ["gpt-4o-mini"]
        assert kwargs["providers"] == ["openai"]
        assert kwargs["expires_at"] is None

    @patch("agentcc.views.api_key.auth_bridge")
    def test_create_without_a_loaded_gateway_still_creates_a_key(
        self, mock_bridge, auth_client, organization, workspace
    ):
        mock_bridge.provision_key.return_value = (
            _provisioned(organization, workspace),
            "pk-strict-no-gateway",
        )

        response = auth_client.post(
            API_KEYS_URL,
            {"gateway_id": None, "name": "strict-key"},
            format="json",
        )

        assert response.status_code == status.HTTP_201_CREATED, response.content
        assert response.json()["result"]["key"] == "pk-strict-no-gateway"

    @patch("agentcc.views.api_key.auth_bridge")
    def test_create_passes_the_chosen_expiry_to_the_key(
        self, mock_bridge, auth_client, organization, workspace
    ):
        expires_at = (timezone.now() + timedelta(days=30)).replace(microsecond=0)
        mock_bridge.provision_key.return_value = (
            _provisioned(organization, workspace, expires_at=expires_at),
            "pk-strict-full-key",
        )

        response = auth_client.post(
            API_KEYS_URL,
            {"name": "strict-key", "expires_at": expires_at.isoformat()},
            format="json",
        )

        assert response.status_code == status.HTTP_201_CREATED, response.content
        assert mock_bridge.provision_key.call_args.kwargs["expires_at"] == expires_at

    @patch("agentcc.views.api_key.auth_bridge")
    def test_create_refuses_an_expiry_in_the_past(self, mock_bridge, auth_client):
        before = _key_count()
        past = timezone.now() - timedelta(minutes=1)

        response = auth_client.post(
            API_KEYS_URL,
            {"name": "strict-key", "expires_at": past.isoformat()},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
        assert "Expiry must be in the future." in response.json()["result"]
        mock_bridge.provision_key.assert_not_called()
        assert _key_count() == before
