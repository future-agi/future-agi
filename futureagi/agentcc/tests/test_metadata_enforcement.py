"""Required metadata is per-key, org scoped and retained in request logs."""

import json
from pathlib import Path
from unittest.mock import patch

import pytest

from agentcc.models import AgentccAPIKey, AgentccCustomPropertySchema, AgentccOrgConfig
from agentcc.serializers.api_key import AgentccAPIKeyUpdateSerializer
from agentcc.services.auth_bridge import gateway_key_payload, update_key
from agentcc.services.config_push import _build_payload
from agentcc.services.metadata_validation import validate_metadata


def test_metadata_validation_parity():
    fixtures = (
        Path(__file__).resolve().parents[3]
        / "api_contracts/gateway/metadata-validation-fixtures.json"
    )
    for case in json.loads(fixtures.read_text()):
        assert (
            validate_metadata(case["metadata"], case["properties"]) == case["errors"]
        ), case["name"]


@pytest.mark.parametrize("mode", ["off", "log_only", "reject"])
def test_key_metadata_enforcement_contract(mode):
    serializer = AgentccAPIKeyUpdateSerializer(data={"metadata_enforcement": mode})
    assert serializer.is_valid(), serializer.errors
    assert serializer.validated_data["metadata_enforcement"] == mode


def test_invalid_metadata_enforcement_rejected():
    serializer = AgentccAPIKeyUpdateSerializer(data={"metadata_enforcement": "ignore"})
    assert not serializer.is_valid()
    assert "metadata_enforcement" in serializer.errors


def test_key_sync_retains_mode_and_old_keys_default_off(organization, workspace):
    key = AgentccAPIKey.objects.create(
        organization=organization,
        workspace=workspace,
        gateway_key_id="metadata-key",
        name="metadata",
    )
    assert key.metadata_enforcement == "off"
    assert gateway_key_payload(key)["metadata_enforcement"] == "off"
    with patch("agentcc.services.auth_bridge.get_gateway_client") as client:
        update_key(key, metadata_enforcement="reject")
        client.return_value.update_key.assert_called_once_with(
            "metadata-key", metadata_enforcement="reject"
        )
    key.refresh_from_db()
    assert gateway_key_payload(key)["metadata_enforcement"] == "reject"
    assert AgentccOrgConfig.no_workspace_objects.filter(
        organization=organization, is_active=True
    ).exists()


def test_org_sync_exports_current_schema_without_defaults(organization):
    config = AgentccOrgConfig.no_workspace_objects.create(organization=organization)
    prop = AgentccCustomPropertySchema.no_workspace_objects.create(
        organization=organization,
        name="application",
        required=True,
        default_value="must-not-satisfy-caller",
    )
    with patch("agentcc.services.config_push._assemble_providers", return_value={}):
        payload = _build_payload(str(organization.id), config)
    assert payload["metadata_schema"] == {
        "properties": [
            {
                "name": "application",
                "property_type": "string",
                "required": True,
                "allowed_values": [],
            }
        ]
    }
    prop.required = False
    prop.save(update_fields=["required"])
    with patch("agentcc.services.config_push._assemble_providers", return_value={}):
        assert (
            _build_payload(str(organization.id), config)["metadata_schema"][
                "properties"
            ][0]["required"]
            is False
        )
    prop.delete()
    with patch("agentcc.services.config_push._assemble_providers", return_value={}):
        assert _build_payload(str(organization.id), config)["metadata_schema"] == {
            "properties": []
        }


@pytest.mark.parametrize(
    "flag,expected",
    [("true", ["warning", "rejected"]), ("false", ["clean", "empty", "null"])],
)
def test_request_log_metadata_filter(organization, flag, expected):
    from types import SimpleNamespace

    from django.http import QueryDict

    from agentcc.models import AgentccRequestLog
    from agentcc.views.request_log import AgentccRequestLogViewSet

    for request_id, metadata, status in [
        ("warning", {"metadata_error": "Missing required property: application"}, 200),
        ("rejected", {"metadata_error": "Missing required property: application"}, 400),
        ("clean", {}, 200),
        ("empty", {"metadata_error": ""}, 200),
        ("null", {"metadata_error": None}, 200),
    ]:
        AgentccRequestLog.no_workspace_objects.create(
            organization=organization,
            request_id=request_id,
            metadata=metadata,
            status_code=status,
        )
    view = AgentccRequestLogViewSet()
    view.request = SimpleNamespace(query_params=QueryDict(f"metadata_error={flag}"))
    filtered = view._apply_filters(
        AgentccRequestLog.no_workspace_objects.filter(organization=organization)
    )
    assert set(filtered.values_list("request_id", flat=True)) == set(expected)


@pytest.mark.parametrize("mode", ["reject", "log_only", "off"])
def test_update_sends_metadata_enforcement_in_http_body(monkeypatch, mode):
    from functools import partial

    import httpx

    from agentcc.services.gateway_client import GatewayClient

    requests = []

    def transport(request):
        requests.append(request)
        return httpx.Response(200, json={"ok": True})

    monkeypatch.setattr(
        httpx, "Client", partial(httpx.Client, transport=httpx.MockTransport(transport))
    )
    GatewayClient("https://gateway.test").update_key("key-1", metadata_enforcement=mode)
    assert requests[0].method == "PUT"
    assert requests[0].url.path == "/-/keys/key-1"
    assert json.loads(requests[0].content) == {"metadata_enforcement": mode}


def test_org_sync_excludes_project_scoped_requirements(organization):
    from agentcc.models import AgentccProject
    from agentcc.services.config_push import _load_metadata_properties

    project = AgentccProject.no_workspace_objects.create(
        organization=organization, name="project-a"
    )
    AgentccCustomPropertySchema.no_workspace_objects.create(
        organization=organization,
        project=project,
        name="project_only",
        required=True,
    )
    AgentccCustomPropertySchema.no_workspace_objects.create(
        organization=organization,
        name="shared",
        required=True,
    )
    assert [row["name"] for row in _load_metadata_properties(organization.id)] == [
        "shared"
    ]


def test_metadata_error_is_a_log_query_not_mcp_tool_result():
    from agentcc.serializers.contracts import GatewayMCPToolTestResultSerializer
    from agentcc.serializers.request_queries import GatewayRequestLogQuerySerializer

    query = GatewayRequestLogQuerySerializer(data={"metadata_error": "true"})
    assert query.is_valid(), query.errors
    assert query.validated_data["metadata_error"] is True
    assert "metadata_error" not in GatewayMCPToolTestResultSerializer().fields
