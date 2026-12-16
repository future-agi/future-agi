from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from rest_framework import status
from rest_framework.test import APIRequestFactory, force_authenticate

from agentcc.services.gateway_client import GatewayClient, GatewayClientError
from agentcc.views.gateway import AgentccGatewayViewSet

pytestmark = [pytest.mark.unit]


def _invoke_providers(gateway_client, org):
    factory = APIRequestFactory()
    request = factory.get("/agentcc/gateways/default/providers/")
    user = SimpleNamespace(
        id="user-1",
        pk="user-1",
        is_authenticated=True,
        is_active=True,
        organization=org,
        organization_role="Owner",
    )
    force_authenticate(request, user=user)
    request.organization = org

    empty_qs = MagicMock()
    empty_qs.values.return_value.annotate.return_value = []

    view = AgentccGatewayViewSet.as_view({"get": "providers"})
    with (
        patch("agentcc.views.gateway.get_gateway_client", return_value=gateway_client),
        patch("agentcc.views.gateway._providers_in_scope", return_value=[]),
        patch("agentcc.views.gateway._request_logs_in_scope", return_value=empty_qs),
        patch("agentcc.views.gateway.AgentccProviderCredential"),
    ):
        response = view(request, pk="default")
    response.render()
    return response


def test_get_providers_attaches_gateway_models_when_gateway_returns_them():
    gateway_models = [
        {
            "id": "anthropic/claude-haiku-4.5",
            "owned_by": "openrouter",
            "pricing": {"input_per_m_tokens": 1.0, "output_per_m_tokens": 5.0},
            "max_input_tokens": 200000,
            "max_output_tokens": 8192,
        }
    ]
    mock_client = MagicMock()
    mock_client.provider_health.return_value = {"providers": []}
    mock_client.get_org_models.return_value = {
        "object": "list",
        "data": gateway_models,
    }
    org = SimpleNamespace(id="org-123", pk="org-123")

    response = _invoke_providers(mock_client, org)

    assert response.status_code == status.HTTP_200_OK
    result = response.data["result"]
    assert result["providers"] == []
    assert result["gateway_models"] == gateway_models
    mock_client.get_org_models.assert_called_once_with("org-123")


def test_get_providers_keeps_providers_payload_if_org_models_call_fails():
    mock_client = MagicMock()
    mock_client.provider_health.return_value = {"providers": []}
    mock_client.get_org_models.side_effect = GatewayClientError("models unavailable")
    org = SimpleNamespace(id="org-123", pk="org-123")

    response = _invoke_providers(mock_client, org)

    assert response.status_code == status.HTTP_200_OK
    assert response.data["result"] == {"providers": []}


def test_gateway_client_get_org_models_encodes_org_id():
    client = GatewayClient(base_url="http://gw.test", admin_token="adm-tok")
    with patch.object(
        client, "_request", return_value={"object": "list", "data": []}
    ) as mock_req:
        resp = client.get_org_models("org/with space")

    assert resp == {"object": "list", "data": []}
    mock_req.assert_called_once_with("GET", "/-/orgs/org%2Fwith%20space/models")
