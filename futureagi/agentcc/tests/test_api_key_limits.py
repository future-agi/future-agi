"""GET /agentcc/api-keys/<id>/limits/: the gateway's limits and usage of one key."""

from unittest.mock import patch

import pytest

from accounts.models.organization import Organization
from agentcc.models import AgentccAPIKey
from agentcc.services.gateway_client import GatewayClient, GatewayClientError

pytestmark = [pytest.mark.django_db, pytest.mark.api]

REQUEST = "agentcc.services.gateway_client.GatewayClient._request"


def _key(organization, workspace=None):
    return AgentccAPIKey.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        gateway_key_id=f"gw-{organization.id}",
        key_prefix="fagi_test",
        key_hash="a" * 64,
        name="A key",
    )


def _limits(client, key):
    return client.get(f"/agentcc/api-keys/{key.pk}/limits/")


def test_the_gateways_answer_keeps_its_nested_values(
    auth_client, organization, workspace
):
    key = _key(organization, workspace)
    answer = {
        "rate_limits": {"rpm": {"limit": 60, "remaining": 59}},
        "budgets": [{"level": "key", "limit_usd": 5.5, "per_model": {"m": None}}],
        "reset_at": "2026-12-31T00:00:00Z",
    }
    with patch(REQUEST, return_value=answer) as asked:
        response = _limits(auth_client, key)
    assert response.status_code == 200, response.content
    assert response.json()["result"] == {
        "object": "gateway.limits",
        "key_id": str(key.pk),
        "rate_limits": answer["rate_limits"],
        "budgets": answer["budgets"],
        "credits": {},
        "account_pools": [],
        "resets_at": "2026-12-31T00:00:00Z",
    }
    assert asked.call_args.args == ("GET", f"/-/orgs/{organization.id}/limits/usage")
    assert asked.call_args.kwargs["params"] == {
        "key_id": str(key.pk),
        "org_id": str(organization.id),
    }


def test_an_older_gateway_is_asked_by_key():
    answers = [GatewayClientError("no route", status_code=404), {"credits": {"a": 1}}]
    client = GatewayClient.__new__(GatewayClient)
    with patch(REQUEST, side_effect=answers) as asked:
        result = client.key_limits("key-1", org_id="org-1")
    assert asked.call_args.args == ("GET", "/-/keys/key-1/limits")
    assert (result["credits"], result["budgets"]) == ({"a": 1}, [])


def test_a_gateway_that_is_down_is_not_an_empty_answer(
    auth_client, organization, workspace
):
    key = _key(organization, workspace)
    internal = "http://gateway.internal:8090 refused"
    with patch(REQUEST, side_effect=GatewayClientError(internal, status_code=503)):
        response = _limits(auth_client, key)
    assert response.status_code == 503
    assert "gateway.internal" not in response.content.decode()


def test_a_key_of_another_organization_is_not_found(auth_client):
    other = Organization.objects.create(name="Another organization")
    with patch(REQUEST) as asked:
        assert _limits(auth_client, _key(other)).status_code == 404
    asked.assert_not_called()
