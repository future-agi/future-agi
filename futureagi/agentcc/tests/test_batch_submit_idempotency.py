"""Batch submit maps uncertain gateway answers to the existing error envelope.

These cover the submission path for a console that offers batch submission;
console_batch_submission_available is patched on for them.
"""

import json
from functools import partial
from unittest.mock import patch

import httpx
import pytest
from rest_framework import status

from agentcc.views.gateway import AgentccGatewayViewSet

MESSAGE = (
    "The gateway could not confirm the batch was accepted. "
    "If a batch ID is shown, look it up before submitting again; "
    "another submission may run the same work twice."
)


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize(
    ("gateway_status", "body", "expected_message"),
    [
        (
            202,
            {"status": "outcome_unknown", "batch_id": "batch-1"},
            MESSAGE + " Batch ID: batch-1",
        ),
        (202, {"status": "outcome_unknown"}, MESSAGE),
        (503, {"error": "batch store unavailable, try again"}, MESSAGE),
    ],
    ids=["unknown-with-id", "unknown-without-id", "store-unavailable"],
)
def test_batch_submit_gateway_error(
    auth_client, monkeypatch, gateway_status, body, expected_message
):
    sent = []

    def transport(request):
        sent.append(request)
        return httpx.Response(gateway_status, json=body)

    monkeypatch.setattr(
        httpx, "Client", partial(httpx.Client, transport=httpx.MockTransport(transport))
    )
    with (
        patch(
            "agentcc.views.gateway.console_batch_submission_available",
            return_value=True,
        ),
        patch.object(AgentccGatewayViewSet, "_current_org_id", return_value="org-a"),
        patch("agentcc.views.gateway.cache") as cache,
    ):
        response = auth_client.post(
            "/agentcc/gateways/default/submit-batch/",
            {"requests": [{"model": "m"}]},
            format="json",
            HTTP_IDEMPOTENCY_KEY="not-forwarded",
        )

    (request,) = sent
    assert (request.method, request.url.path) == ("POST", "/-/batches")
    assert json.loads(request.content) == {
        "requests": [{"model": "m"}],
        "max_concurrency": 5,
    }
    assert request.headers["X-Agentcc-Batch-Owner"] == "org-a"
    assert "Idempotency-Key" not in request.headers
    assert response.status_code == status.HTTP_400_BAD_REQUEST
    error = response.json()
    assert error["status"] is False
    assert error["result"] == expected_message
    if "batch_id" in body:
        cache.set.assert_called_once_with(
            "agentcc_batch:batch-1", "org-a", timeout=86400
        )
    else:
        cache.set.assert_not_called()


@pytest.mark.integration
@pytest.mark.api
def test_batch_submit_keeps_an_accepted_batch_when_the_cache_write_fails(
    auth_client, monkeypatch
):
    sent = []
    accepted = {"batch_id": "batch-2", "status": "processing"}

    def transport(request):
        sent.append(request)
        return httpx.Response(202, json=accepted)

    monkeypatch.setattr(
        httpx, "Client", partial(httpx.Client, transport=httpx.MockTransport(transport))
    )
    with (
        patch(
            "agentcc.views.gateway.console_batch_submission_available",
            return_value=True,
        ),
        patch.object(AgentccGatewayViewSet, "_current_org_id", return_value="org-a"),
        patch("agentcc.views.gateway.cache") as cache,
    ):
        cache.set.side_effect = ConnectionError("cache-host.internal:6379 refused")
        response = auth_client.post(
            "/agentcc/gateways/default/submit-batch/",
            {"requests": [{"model": "m"}]},
            format="json",
        )

    assert len(sent) == 1
    assert response.status_code == status.HTTP_200_OK
    body = response.json()
    assert body["result"]["batch_id"] == "batch-2"
    assert "cache-host" not in json.dumps(body)
    assert "submitting again" not in json.dumps(body)
