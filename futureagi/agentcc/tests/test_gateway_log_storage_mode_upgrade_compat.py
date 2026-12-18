"""Regression tests for pushing org configs that carry
``privacy.gateway_log_storage_mode`` to a gateway that predates the field and
strict-decodes org configs."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from agentcc.services import config_push
from agentcc.services.gateway_client import GatewayClient, GatewayClientError


def _older_gateway_unknown_field_error() -> GatewayClientError:
    return GatewayClientError(
        (
            "Gateway returned 400: "
            '{"error":{"code":"invalid_json","message":"Invalid JSON: json: unknown field \\"gateway_log_storage_mode\\""}}'
        ),
        status_code=400,
        error_code="invalid_json",
    )


def test_set_org_config_sends_log_storage_mode_in_one_put():
    client = GatewayClient("http://gw-new:8080", admin_token="tok")

    with patch.object(client, "_request", return_value={"status": "ok"}) as mock_req:
        res = client.set_org_config(
            "org-1",
            {
                "privacy": {
                    "content_mode": "metadata",
                    "gateway_log_storage_mode": "off",
                }
            },
        )

    assert res == {"status": "ok"}
    mock_req.assert_called_once()
    assert mock_req.call_args.args[:2] == ("PUT", "/-/orgs/org-1/config")
    privacy = mock_req.call_args.kwargs["json_body"]["privacy"]
    assert privacy["gateway_log_storage_mode"] == "off"
    assert privacy["content_mode"] == "metadata"


def test_set_org_config_raises_the_older_gateway_rejection_without_retrying():
    client = GatewayClient("http://gw-old:8080", admin_token="tok")
    rejection = _older_gateway_unknown_field_error()

    with (
        patch.object(client, "_request", side_effect=rejection) as mock_req,
        pytest.raises(GatewayClientError) as exc_info,
    ):
        client.set_org_config("org-2", {"privacy": {"gateway_log_storage_mode": "off"}})

    assert exc_info.value is rejection
    assert mock_req.call_count == 1


def test_push_org_config_reports_failure_against_older_gateway():
    client = GatewayClient("http://gw-old-e2e:8080", admin_token="tok")
    fake_cfg = SimpleNamespace(
        version=1,
        updated_at=None,
        id=None,
        guardrails=None,
        routing=None,
        cache=None,
        rate_limiting=None,
        budgets=None,
        cost_tracking=None,
        ip_acl=None,
        alerting=None,
        privacy={"content_mode": "metadata"},
        tool_policy=None,
        mcp=None,
        a2a=None,
        audit=None,
        model_database=None,
        model_map=None,
    )

    with (
        patch.object(config_push, "get_gateway_client", return_value=client),
        patch.object(config_push, "_load_metadata_properties", return_value=[]),
        patch.object(config_push, "_load_guardrail_policies", return_value=[]),
        patch.object(config_push, "_load_routing_policies", return_value=[]),
        patch.object(config_push, "_assemble_providers", return_value={}),
        patch.object(config_push, "resolve_org_log_storage_mode", return_value="off"),
        patch.object(
            client, "_request", side_effect=_older_gateway_unknown_field_error()
        ) as mock_req,
    ):
        synced = config_push.push_org_config("org-e2e", fake_cfg, replica_only=True)

    assert synced is False
    assert mock_req.call_count == 1
    sent_privacy = mock_req.call_args.kwargs["json_body"]["privacy"]
    assert sent_privacy["gateway_log_storage_mode"] == "off"


def test_deploy_readme_states_older_gateway_rejects_log_storage_mode_pushes():
    readme = (Path(__file__).resolve().parents[3] / "deploy" / "README.md").read_text(
        encoding="utf-8"
    )
    assert "privacy.gateway_log_storage_mode" in readme
    assert "AGENTCC_GATEWAY_VERSION" in readme
    assert "pushes still succeed" not in readme
    assert "/-/orgs/configs/bulk" not in readme
