"""What a key change answers when the gateway does not make it."""

from unittest.mock import MagicMock, patch

import pytest
from rest_framework import status

from agentcc.models import AgentccAPIKey
from agentcc.services.gateway_client import GatewayClientError

pytestmark = pytest.mark.django_db

API_KEYS_URL = "/agentcc/api-keys/"
SECRET = "sk-agentcc-" + "d" * 48

STARTING = GatewayClientError("Gateway returned 503: starting", status_code=503)
NO_CONNECTION = GatewayClientError("Cannot connect to gateway at http://gateway:8090")
REFUSED = GatewayClientError("Gateway returned 400: bad metadata", status_code=400)


@pytest.fixture
def gateway():
    client = MagicMock()
    with patch("agentcc.services.auth_bridge.get_gateway_client", return_value=client):
        yield client


@pytest.fixture
def key(organization, workspace):
    return AgentccAPIKey.objects.create(
        gateway_key_id="gw-errors",
        name="before",
        organization=organization,
        workspace=workspace,
    )


def _create(client, key):
    return client.post(API_KEYS_URL, {"name": "new"}, format="json")


def _update(client, key):
    return client.patch(f"{API_KEYS_URL}{key.id}/", {"name": "after"}, format="json")


def _delete(client, key):
    return client.delete(f"{API_KEYS_URL}{key.id}/")


def _sync(client, key):
    return client.post(f"{API_KEYS_URL}sync/")


CHANGES = pytest.mark.parametrize(
    "call, method",
    [
        (_create, "create_key"),
        (_update, "update_key"),
        (_delete, "revoke_key"),
        (_sync, "list_keys"),
    ],
)


@CHANGES
@pytest.mark.parametrize("error", [STARTING, NO_CONNECTION])
def test_an_unavailable_gateway_is_a_503_and_the_same_call_works_later(
    auth_client, gateway, key, call, method, error
):
    getattr(gateway, method).side_effect = error

    resp = call(auth_client, key)

    assert resp.status_code == status.HTTP_503_SERVICE_UNAVAILABLE, resp.content
    body = resp.json()
    assert body["code"] == "gateway_unavailable"
    assert body["message"] == (
        "The gateway is not available right now. Try again in a moment."
    )
    assert str(error) not in resp.content.decode()
    key.refresh_from_db()
    assert (key.name, key.status, key.deleted) == (
        "before",
        AgentccAPIKey.ACTIVE,
        False,
    )
    assert AgentccAPIKey.objects.count() == 1

    getattr(gateway, method).side_effect = None
    gateway.create_key.return_value = {"id": "gw-new", "key": SECRET}
    gateway.list_keys.return_value = {"data": []}
    resp = call(auth_client, key)

    assert status.is_success(resp.status_code), resp.content
    assert getattr(gateway, method).call_count == 2


@CHANGES
def test_a_refusal_of_the_gateway_stays_a_400_with_its_reason(
    auth_client, gateway, key, call, method
):
    getattr(gateway, method).side_effect = REFUSED

    resp = call(auth_client, key)

    assert resp.status_code == status.HTTP_400_BAD_REQUEST, resp.content
    assert "bad metadata" in resp.json()["message"]
