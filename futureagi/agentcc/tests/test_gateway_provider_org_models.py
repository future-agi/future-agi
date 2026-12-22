from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from django.db.models import Q
from rest_framework import status
from rest_framework.test import APIRequestFactory, force_authenticate

from agentcc.services.gateway_client import GatewayClient, GatewayClientError
from agentcc.views.gateway import AgentccGatewayViewSet

pytestmark = [pytest.mark.unit]


def _make_cred(provider_name, workspace_id=None, models_list=None):
    return SimpleNamespace(
        id=f"cred-{provider_name}",
        provider_name=provider_name,
        display_name=provider_name,
        base_url="",
        api_format="openai",
        models_list=list(models_list or []),
        workspace_id=workspace_id,
    )


def _matches_q(cred, q_obj):
    if isinstance(q_obj, Q):
        results = [_matches_q(cred, child) for child in q_obj.children]
        matched = any(results) if q_obj.connector == Q.OR else all(results)
        return (not matched) if q_obj.negated else matched
    key, value = q_obj
    if key == "workspace__isnull":
        return (cred.workspace_id is None) is bool(value)
    if key == "workspace_id":
        return cred.workspace_id == value
    raise AssertionError(f"Unexpected Q filter: {key}={value!r}")


class _FakeProviderQuerySet:
    def __init__(self, creds):
        self._creds = list(creds)

    def filter(self, *args, **kwargs):
        matched = [c for c in self._creds if all(_matches_q(c, q) for q in args)]
        for key, value in kwargs.items():
            if key == "workspace__isnull":
                matched = [
                    c for c in matched if (c.workspace_id is None) is bool(value)
                ]
            elif key == "workspace_id":
                matched = [c for c in matched if c.workspace_id == value]
        return _FakeProviderQuerySet(matched)

    def values_list(self, field, flat=False):
        assert flat is True
        return [getattr(c, field) for c in self._creds]

    def none(self):
        return _FakeProviderQuerySet([])

    def __iter__(self):
        return iter(self._creds)


def _invoke_providers(
    gateway_client,
    org,
    *,
    creds=(),
    workspace=None,
    organization_role="Owner",
):
    factory = APIRequestFactory()
    request = factory.get("/agentcc/gateways/default/providers/")
    user = SimpleNamespace(
        id="user-1",
        pk="user-1",
        is_authenticated=True,
        is_active=True,
        organization=org,
        organization_role=organization_role,
        has_global_workspace_access=lambda _org: (
            organization_role in ("Owner", "Admin")
        ),
    )
    force_authenticate(request, user=user)
    request.organization = org
    if workspace is not None:
        request.workspace = workspace

    empty_qs = MagicMock()
    empty_qs.values.return_value.annotate.return_value = []

    cred_model = MagicMock()
    cred_model.no_workspace_objects.filter.return_value = _FakeProviderQuerySet(creds)

    view = AgentccGatewayViewSet.as_view({"get": "providers"})
    with (
        patch("agentcc.views.gateway.get_gateway_client", return_value=gateway_client),
        patch("agentcc.views.gateway._request_logs_in_scope", return_value=empty_qs),
        patch(
            "agentcc.views.gateway._metric_buckets_in_scope", return_value=empty_qs
        ),
        patch(
            "agentcc.views.gateway._default_workspace_ids_for_org", return_value=set()
        ),
        patch("agentcc.views.gateway.AgentccProviderCredential", cred_model),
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
    creds = [
        _make_cred(
            "openrouter", workspace_id=None, models_list=["anthropic/claude-haiku-4.5"]
        )
    ]

    response = _invoke_providers(mock_client, org, creds=creds)

    assert response.status_code == status.HTTP_200_OK
    result = response.data["result"]
    assert [p["name"] for p in result["providers"]] == ["openrouter"]
    assert result["gateway_models"] == gateway_models
    mock_client.get_org_models.assert_called_once_with("org-123")


def test_get_providers_hides_out_of_scope_workspace_gateway_models():
    org_model = {
        "id": "anthropic/claude-haiku-4.5",
        "owned_by": "openrouter",
        "pricing": {"input_per_m_tokens": 1.0, "output_per_m_tokens": 5.0},
        "max_input_tokens": 200000,
        "max_output_tokens": 8192,
    }
    ws_b_model = {
        "id": "gpt-4o-mini",
        "owned_by": "ws-b-openai",
        "pricing": {"input_per_m_tokens": 0.15, "output_per_m_tokens": 0.6},
        "max_input_tokens": 128000,
        "max_output_tokens": 16384,
    }
    ws_a_secret_model = {
        "id": "ws-a-private-model",
        "owned_by": "ws-a-custom",
        "pricing": {"input_per_m_tokens": 99.0, "output_per_m_tokens": 199.0},
        "max_input_tokens": 64000,
        "max_output_tokens": 4096,
    }
    auto_model = {"id": "auto", "owned_by": "agentcc", "mode": "chat"}
    managed_model = {
        "id": "google/gemini-2.5-pro",
        "owned_by": "google",
        "pricing": {"input_per_m_tokens": 1.25, "output_per_m_tokens": 10.0},
    }

    mock_client = MagicMock()
    mock_client.provider_health.return_value = {"providers": []}
    mock_client.get_org_models.return_value = {
        "object": "list",
        "data": [org_model, ws_b_model, ws_a_secret_model, auto_model, managed_model],
    }
    org = SimpleNamespace(id="org-123", pk="org-123")
    ws_b = SimpleNamespace(id="ws-b", organization_id="org-123")
    creds = [
        _make_cred(
            "openrouter", workspace_id=None, models_list=["anthropic/claude-haiku-4.5"]
        ),
        _make_cred("ws-b-openai", workspace_id="ws-b", models_list=["gpt-4o-mini"]),
        _make_cred(
            "ws-a-custom", workspace_id="ws-a", models_list=["ws-a-private-model"]
        ),
    ]

    response = _invoke_providers(
        mock_client,
        org,
        creds=creds,
        workspace=ws_b,
        organization_role="Member",
    )

    assert response.status_code == status.HTTP_200_OK
    result = response.data["result"]
    assert {p["name"] for p in result["providers"]} == {"openrouter", "ws-b-openai"}
    assert result["gateway_models"] == [
        org_model,
        ws_b_model,
        auto_model,
        managed_model,
    ]


def test_get_providers_non_admin_without_workspace_hides_credential_gateway_models():
    org_model = {
        "id": "anthropic/claude-haiku-4.5",
        "owned_by": "openrouter",
        "pricing": {"input_per_m_tokens": 1.0, "output_per_m_tokens": 5.0},
    }
    ws_a_model = {
        "id": "ws-a-private-model",
        "owned_by": "ws-a-custom",
        "pricing": {"input_per_m_tokens": 99.0, "output_per_m_tokens": 199.0},
    }
    auto_model = {"id": "auto", "owned_by": "agentcc", "mode": "chat"}
    managed_model = {
        "id": "google/gemini-2.5-pro",
        "owned_by": "google",
        "pricing": {"input_per_m_tokens": 1.25, "output_per_m_tokens": 10.0},
    }

    mock_client = MagicMock()
    mock_client.provider_health.return_value = {"providers": []}
    mock_client.get_org_models.return_value = {
        "object": "list",
        "data": [org_model, ws_a_model, auto_model, managed_model],
    }
    org = SimpleNamespace(id="org-123", pk="org-123")
    creds = [
        _make_cred("openrouter", workspace_id=None),
        _make_cred("ws-a-custom", workspace_id="ws-a"),
    ]

    response = _invoke_providers(
        mock_client,
        org,
        creds=creds,
        workspace=None,
        organization_role="Member",
    )

    assert response.status_code == status.HTTP_200_OK
    result = response.data["result"]
    assert result["providers"] == []
    assert result["gateway_models"] == [auto_model, managed_model]


def test_get_providers_keeps_providers_payload_if_org_models_call_fails():
    mock_client = MagicMock()
    mock_client.provider_health.return_value = {"providers": []}
    mock_client.get_org_models.side_effect = GatewayClientError("models unavailable")
    org = SimpleNamespace(id="org-123", pk="org-123")

    with patch("agentcc.views.gateway.logger.warning") as mock_warn:
        response = _invoke_providers(mock_client, org)

    assert response.status_code == status.HTTP_200_OK
    assert response.data["result"] == {"providers": []}
    mock_warn.assert_called_once()
    assert mock_warn.call_args.args == ("providers_org_models_fetch_failed",)


def test_gateway_client_get_org_models_encodes_org_id():
    client = GatewayClient(base_url="http://gw.test", admin_token="adm-tok")
    with patch.object(
        client, "_request", return_value={"object": "list", "data": []}
    ) as mock_req:
        resp = client.get_org_models("org/with space")

    assert resp == {"object": "list", "data": []}
    mock_req.assert_called_once_with("GET", "/-/orgs/org%2Fwith%20space/models")
