"""GET /agentcc/api-keys/<id>/limits/: the gateway's limits and usage of one key."""

from unittest.mock import patch

import pytest

from accounts.models.organization import Organization
from agentcc.models import AgentccAPIKey
from agentcc.services.gateway_client import GatewayClient, GatewayClientError

pytestmark = [pytest.mark.django_db, pytest.mark.api]

REQUEST = "agentcc.services.gateway_client.GatewayClient._request"


def _key(organization, workspace=None, gateway_key_id="key_0123456789abcdef01234567"):
    return AgentccAPIKey.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        gateway_key_id=gateway_key_id,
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
    with patch(REQUEST, return_value=answer):
        response = _limits(auth_client, key)
    assert response.status_code == 200, response.content
    assert response.json()["result"] == {
        "object": "gateway.limits",
        "key_id": key.gateway_key_id,
        "rate_limits": answer["rate_limits"],
        "budgets": answer["budgets"],
        "credits": {},
        "account_pools": [],
        "resets_at": "2026-12-31T00:00:00Z",
    }


def test_the_gateway_is_asked_by_its_own_key_id(auth_client, organization, workspace):
    """The gateway does not know the row's ID, and answers 404 to it."""
    key = _key(organization, workspace)
    assert str(key.pk) != key.gateway_key_id

    def gateway(method, path, params=None, **_):
        if key.gateway_key_id not in (path.split("/")[3], (params or {}).get("key_id")):
            raise GatewayClientError("key_id was not found", status_code=404)
        return {"rate_limits": {"rpm": {"limit": 2}}}

    with patch(REQUEST, side_effect=gateway) as asked:
        response = _limits(auth_client, key)
    assert response.status_code == 200, response.content
    assert response.json()["result"]["rate_limits"] == {"rpm": {"limit": 2}}
    asked.assert_called_once_with(
        "GET",
        f"/-/orgs/{organization.id}/limits/usage",
        params={"key_id": key.gateway_key_id, "org_id": str(organization.id)},
    )
    assert str(key.pk) not in str(asked.call_args)


@pytest.mark.parametrize("missing", ["", "   "])
def test_a_key_the_gateway_never_had_is_not_found(
    auth_client, organization, workspace, missing
):
    key = _key(organization, workspace, gateway_key_id=missing)
    with patch(REQUEST) as asked:
        response = _limits(auth_client, key)
    assert response.status_code == 404
    assert response.json()["code"] == "gateway_key_id_missing"
    assert "not registered with the gateway" in response.content.decode()
    asked.assert_not_called()


@pytest.mark.parametrize("missing", [None, "", "   "])
@pytest.mark.parametrize("call", ["get_key", "revoke_key", "update_key", "key_limits"])
def test_no_key_request_is_sent_without_a_key_id(call, missing):
    client = GatewayClient.__new__(GatewayClient)
    with patch(REQUEST) as asked, pytest.raises(GatewayClientError) as refused:
        getattr(client, call)(missing)
    assert refused.value.status_code == 404
    asked.assert_not_called()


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
