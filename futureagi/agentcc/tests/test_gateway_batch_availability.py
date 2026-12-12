"""Batch jobs where this console cannot submit them.

The gateway read reports delegated_batch_available false, submit-batch refuses
before any gateway call, and a batch is read or cancelled by its ID as the
caller's organization (org_id) with the admin token.
"""

from functools import partial
from unittest.mock import MagicMock, patch

import httpx
import pytest
from rest_framework import status

from agentcc.services.gateway_client import GatewayClient, GatewayClientError
from agentcc.views.gateway import AgentccGatewayViewSet

GATEWAY = "/agentcc/gateways/default/"
UNAVAILABLE_CODE = "feature_unavailable_733"
UNAVAILABLE_MESSAGE = (
    "Unavailable in this release: Batch submission is turned off on this "
    "deployment."
)


def _health_client(health):
    client = MagicMock()
    if isinstance(health, Exception):
        client.health_check.side_effect = health
    else:
        client.health_check.return_value = health
    return client


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize(
    "path", ["/agentcc/gateways/", GATEWAY], ids=["list", "retrieve"]
)
@pytest.mark.parametrize(
    "health",
    [
        {"status": "ok"},
        {"status": "ok", "delegated_batch_available": True},
        GatewayClientError("unreachable"),
    ],
    ids=["healthy", "health-says-available", "unreachable"],
)
def test_gateway_read_reports_batch_submission_unavailable(auth_client, path, health):
    with patch(
        "agentcc.views.gateway.get_gateway_client",
        return_value=_health_client(health),
    ):
        response = auth_client.get(path)

    assert response.status_code == status.HTTP_200_OK
    result = response.json()["result"]
    gateway = result[0] if isinstance(result, list) else result
    assert gateway["delegated_batch_available"] is False


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize(
    ("body", "caller_org"),
    [
        ({"requests": [{"model": "m"}]}, "org-a"),
        ({"requests": [{"model": "m"}], "max_concurrency": 2}, "org-a"),
        ({"requests": []}, "org-a"),
        ({"requests": [{"model": "m"}]}, ""),
    ],
    ids=["one-request", "with-concurrency", "no-requests", "no-organization"],
)
def test_batch_submission_is_refused_before_any_gateway_call(
    auth_client, body, caller_org
):
    with (
        patch("agentcc.views.gateway.get_gateway_client") as get_client,
        patch.object(AgentccGatewayViewSet, "_current_org_id", return_value=caller_org),
        patch("agentcc.views.gateway.cache") as cache,
    ):
        response = auth_client.post(f"{GATEWAY}submit-batch/", body, format="json")

    get_client.assert_not_called()
    get_client.return_value.submit_batch.assert_not_called()
    cache.set.assert_not_called()
    assert response.status_code == status.HTTP_409_CONFLICT
    error = response.json()
    assert error["status"] is False
    assert error["code"] == UNAVAILABLE_CODE
    assert error["message"] == UNAVAILABLE_MESSAGE


def _lookup(auth_client, action, batch_id):
    if action == "get":
        return auth_client.get(f"{GATEWAY}get-batch/?batch_id={batch_id}")
    return auth_client.post(
        f"{GATEWAY}cancel-batch/", {"batch_id": batch_id}, format="json"
    )


ACTIONS = [
    ("get", "GET", "/-/batches/batch-1"),
    ("cancel", "POST", "/-/batches/batch-1/cancel"),
]


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize(
    "recorded_org", [None, "org-a"], ids=["unrecorded", "recorded"]
)
@pytest.mark.parametrize(
    ("action", "method", "path"), ACTIONS, ids=[a[0] for a in ACTIONS]
)
def test_get_and_cancel_ask_the_gateway_as_the_callers_organization(
    auth_client, monkeypatch, recorded_org, action, method, path
):
    sent = []

    def transport(request):
        sent.append(request)
        return httpx.Response(
            200, json={"batch_id": "batch-1", "org_id": "org-a", "status": "completed"}
        )

    monkeypatch.setattr(
        httpx, "Client", partial(httpx.Client, transport=httpx.MockTransport(transport))
    )
    with (
        patch(
            "agentcc.views.gateway.get_gateway_client",
            return_value=GatewayClient("http://gateway.test", "admin-token"),
        ),
        patch.object(AgentccGatewayViewSet, "_current_org_id", return_value="org-a"),
        patch("agentcc.views.gateway.cache") as cache,
    ):
        cache.get.return_value = recorded_org
        response = _lookup(auth_client, action, "batch-1")

    assert response.status_code == status.HTTP_200_OK
    assert response.json()["result"]["batch_id"] == "batch-1"
    (request,) = sent
    assert (request.method, request.url.path) == (method, path)
    assert dict(request.url.params) == {"batch_id": "batch-1", "org_id": "org-a"}
    assert request.headers["Authorization"] == "Bearer admin-token"
    assert "X-Agentcc-Batch-Owner" not in request.headers


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize("action", ["get", "cancel"])
def test_a_batch_the_gateway_does_not_find_is_not_found(
    auth_client, monkeypatch, action
):
    def transport(request):
        return httpx.Response(404, json={"error": "batch not found"})

    monkeypatch.setattr(
        httpx, "Client", partial(httpx.Client, transport=httpx.MockTransport(transport))
    )
    with (
        patch(
            "agentcc.views.gateway.get_gateway_client",
            return_value=GatewayClient("http://gateway.test", "admin-token"),
        ),
        patch.object(AgentccGatewayViewSet, "_current_org_id", return_value="org-a"),
        patch("agentcc.views.gateway.cache") as cache,
    ):
        cache.get.return_value = None
        response = _lookup(auth_client, action, "batch-1")

    assert response.status_code == status.HTTP_404_NOT_FOUND
    assert response.json()["message"] == "Batch not found"


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize(
    ("recorded_org", "caller_org"),
    [(None, ""), ("org-b", "org-a")],
    ids=["no-organization", "another-organization"],
)
@pytest.mark.parametrize("action", ["get", "cancel"])
def test_get_and_cancel_do_not_ask_the_gateway_outside_the_callers_organization(
    auth_client, recorded_org, caller_org, action
):
    with (
        patch("agentcc.views.gateway.get_gateway_client") as get_client,
        patch.object(AgentccGatewayViewSet, "_current_org_id", return_value=caller_org),
        patch("agentcc.views.gateway.cache") as cache,
    ):
        cache.get.return_value = recorded_org
        response = _lookup(auth_client, action, "batch-1")

    assert response.status_code == status.HTTP_404_NOT_FOUND
    get_client.return_value.get_batch.assert_not_called()
    get_client.return_value.cancel_batch.assert_not_called()
