"""Regression tests for pushing org configs to older gateways lacking
``privacy.gateway_log_storage_mode`` under strict JSON decoding."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest

from agentcc.services import gateway_client
from agentcc.services.gateway_client import GatewayClient, GatewayClientError


def _older_gateway_unknown_field_error(
    field_name: str = "gateway_log_storage_mode",
) -> GatewayClientError:
    return GatewayClientError(
        (
            "Gateway returned 400: "
            f'{{"error":{{"code":"invalid_json","message":"Invalid JSON: json: unknown field \\"{field_name}\\""}}}}'
        ),
        status_code=400,
        error_code="invalid_json",
    )


@pytest.fixture(autouse=True)
def _reset_gateway_compat_cache():
    clear = getattr(gateway_client, "clear_gateway_capability_cache", None)
    if callable(clear):
        clear()
    yield
    if callable(clear):
        clear()


def test_set_org_config_retries_without_log_storage_mode_on_older_gateway():
    """An older gateway strict-decode rejecting gateway_log_storage_mode does not fail sync."""
    client = GatewayClient("http://gw-old:8080", admin_token="tok")
    seen_bodies: list[dict[str, object]] = []

    def fake_request(method, path, params=None, json_body=None, extra_headers=None):
        seen_bodies.append(json_body)
        if (
            isinstance(json_body, dict)
            and isinstance(json_body.get("privacy"), dict)
            and "gateway_log_storage_mode" in json_body["privacy"]
        ):
            raise _older_gateway_unknown_field_error()
        return {"status": "ok"}

    config = {
        "privacy": {
            "content_mode": "metadata",
            "gateway_log_storage_mode": "off",
        }
    }

    with patch.object(client, "_request", side_effect=fake_request):
        res = client.set_org_config("org-1", config)

    assert res == {"status": "ok"}
    assert len(seen_bodies) == 2
    first_privacy = seen_bodies[0]["privacy"]
    second_privacy = seen_bodies[1]["privacy"]
    assert isinstance(first_privacy, dict)
    assert isinstance(second_privacy, dict)
    assert first_privacy["gateway_log_storage_mode"] == "off"
    assert "gateway_log_storage_mode" not in second_privacy
    assert second_privacy["content_mode"] == "metadata"
    # Caller dict was not mutated.
    assert config["privacy"]["gateway_log_storage_mode"] == "off"


def test_set_org_config_drops_empty_privacy_when_only_log_storage_mode_was_set():
    client = GatewayClient("http://gw-old-empty:8080", admin_token="tok")
    seen_bodies: list[dict[str, object]] = []

    def fake_request(method, path, params=None, json_body=None, extra_headers=None):
        seen_bodies.append(json_body)
        if len(seen_bodies) == 1:
            raise _older_gateway_unknown_field_error()
        return {"status": "ok"}

    with patch.object(client, "_request", side_effect=fake_request):
        res = client.set_org_config(
            "org-2", {"privacy": {"gateway_log_storage_mode": "raw_050"}}
        )

    assert res == {"status": "ok"}
    assert len(seen_bodies) == 2
    assert "privacy" not in seen_bodies[1]


def test_set_org_config_caches_older_gateway_capability_and_recovers_after_ttl():
    """Subsequent pushes skip the rejected field during TTL and re-probe after expiry."""
    clock = [1000.0]
    client = GatewayClient("http://gw-ttl:8080", admin_token="tok")
    seen_bodies: list[dict[str, object]] = []
    upgraded = [False]

    def fake_request(method, path, params=None, json_body=None, extra_headers=None):
        seen_bodies.append(json_body)
        if (
            not upgraded[0]
            and isinstance(json_body, dict)
            and isinstance(json_body.get("privacy"), dict)
            and "gateway_log_storage_mode" in json_body["privacy"]
        ):
            raise _older_gateway_unknown_field_error()
        return {"status": "ok"}

    with (
        patch.object(client, "_request", side_effect=fake_request),
        patch.object(gateway_client, "_monotonic", side_effect=lambda: clock[0]),
    ):
        # First push discovers older gateway and retries once without the field.
        client.set_org_config("org-a", {"privacy": {"gateway_log_storage_mode": "off"}})
        assert len(seen_bodies) == 2

        # Second push within TTL omits the field immediately (1 request, no 400 round-trip).
        clock[0] += 10.0
        client.set_org_config("org-b", {"privacy": {"gateway_log_storage_mode": "off"}})
        assert len(seen_bodies) == 3
        assert "privacy" not in seen_bodies[2]

        # After gateway upgrade and TTL expiry, the field is sent again and accepted.
        upgraded[0] = True
        clock[0] += 3600.0
        client.set_org_config(
            "org-c", {"privacy": {"gateway_log_storage_mode": "observe_100"}}
        )
        assert len(seen_bodies) == 4
        fourth_privacy = seen_bodies[3]["privacy"]
        assert isinstance(fourth_privacy, dict)
        assert fourth_privacy["gateway_log_storage_mode"] == "observe_100"


def test_set_org_config_does_not_swallow_unrelated_400_errors():
    """Unrelated strict-decode or validation 400s must still raise."""
    client = GatewayClient("http://gw-unrelated:8080", admin_token="tok")
    unrelated = GatewayClientError(
        'Gateway returned 400: {"error":{"code":"invalid_json","message":"Invalid JSON: json: unknown field \\"bogus_field\\""}}',
        status_code=400,
        error_code="invalid_json",
    )

    with (
        patch.object(client, "_request", side_effect=unrelated) as mock_req,
        pytest.raises(GatewayClientError) as exc_info,
    ):
        client.set_org_config("org-3", {"privacy": {"gateway_log_storage_mode": "off"}})

    assert exc_info.value is unrelated
    assert mock_req.call_count == 1


def test_deploy_readme_documents_gateway_log_storage_mode_upgrade_order():
    readme = (Path(__file__).resolve().parents[3] / "deploy" / "README.md").read_text(
        encoding="utf-8"
    )
    assert "privacy.gateway_log_storage_mode" in readme
    assert "AGENTCC_GATEWAY_VERSION" in readme


def test_push_org_config_succeeds_against_older_gateway_rejecting_log_storage_mode():
    """End-to-end push_org_config succeeds when an older gateway rejects gateway_log_storage_mode."""
    from types import SimpleNamespace

    from agentcc.services import config_push

    client = GatewayClient("http://gw-old-e2e:8080", admin_token="tok")
    seen_bodies: list[dict[str, object]] = []

    def fake_request(method, path, params=None, json_body=None, extra_headers=None):
        seen_bodies.append(json_body)
        if (
            isinstance(json_body, dict)
            and isinstance(json_body.get("privacy"), dict)
            and "gateway_log_storage_mode" in json_body["privacy"]
        ):
            raise _older_gateway_unknown_field_error()
        return {"status": "ok"}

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
        patch.object(client, "_request", side_effect=fake_request),
    ):
        synced = config_push.push_org_config("org-e2e", fake_cfg, replica_only=True)

    assert synced is True
    assert len(seen_bodies) == 2
    first_privacy = seen_bodies[0]["privacy"]
    second_privacy = seen_bodies[1]["privacy"]
    assert isinstance(first_privacy, dict)
    assert isinstance(second_privacy, dict)
    assert first_privacy["gateway_log_storage_mode"] == "off"
    assert "gateway_log_storage_mode" not in second_privacy
    assert second_privacy["content_mode"] == "metadata"
