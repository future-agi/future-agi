"""A batch submit sends an Idempotency-Key to the gateway, and a submit whose
answer was lost returns that key instead of an error, so a resubmit with it gets
the first batch and does not run or charge the batch twice."""

from functools import partial
from unittest.mock import MagicMock, patch

import httpx
import pytest
from rest_framework import status

from agentcc.views.gateway import AgentccGatewayViewSet

SUBMIT_URL = "/agentcc/gateways/default/submit-batch/"
BODY = {"requests": [{"model": "m"}]}
ACCEPTED = {
    "batch_id": "batch-1",
    "status": "processing",
    "total": 1,
    "max_concurrency": 5,
    "created_at": "2026-01-01T00:00:00Z",
}


@pytest.fixture
def batch_cache():
    """The view's cache, which records the organization of each batch id."""
    with patch("agentcc.views.gateway.cache", MagicMock()) as mock_cache:
        yield mock_cache


@pytest.fixture
def gateway(monkeypatch, batch_cache):
    """Answer the gateway's batch route from a queue of replies (a response, or
    an httpx error class to raise) and record each submit's Idempotency-Key."""
    seen = []
    replies = []

    def transport(request):
        if request.url.path != "/-/batches":
            return httpx.Response(404, json={})
        seen.append(request.headers.get("Idempotency-Key"))
        reply = replies.pop(0)
        if isinstance(reply, type):
            raise reply("no answer from the gateway", request=request)
        return reply

    monkeypatch.setattr(
        httpx, "Client", partial(httpx.Client, transport=httpx.MockTransport(transport))
    )
    with patch.object(
        AgentccGatewayViewSet, "_current_org_id", return_value="org-idem-1"
    ):
        yield seen, replies


@pytest.mark.integration
@pytest.mark.api
class TestBatchSubmitIdempotency:
    def test_a_timed_out_submit_returns_its_key_and_a_resubmit_sends_it(
        self, auth_client, gateway
    ):
        seen, replies = gateway
        replies.append(httpx.ReadTimeout)

        first = auth_client.post(SUBMIT_URL, BODY, format="json")

        assert first.status_code == status.HTTP_202_ACCEPTED
        result = first.json()["result"]
        assert result["status"] == "outcome_unknown"
        key = result["idempotency_key"]
        assert key
        assert "batch_id" not in result
        assert seen == [key]

        replies.append(httpx.Response(202, json=ACCEPTED))
        again = auth_client.post(
            SUBMIT_URL, BODY, format="json", HTTP_IDEMPOTENCY_KEY=key
        )

        assert again.status_code == status.HTTP_200_OK
        assert again.json()["result"]["batch_id"] == "batch-1"
        assert seen == [key, key]

    def test_a_broken_connection_returns_outcome_unknown_with_the_key(
        self, auth_client, gateway
    ):
        seen, replies = gateway
        replies.append(httpx.RemoteProtocolError)

        response = auth_client.post(SUBMIT_URL, BODY, format="json")

        assert response.status_code == status.HTTP_202_ACCEPTED
        result = response.json()["result"]
        assert result["status"] == "outcome_unknown"
        assert seen == [result["idempotency_key"]]

    def test_a_gateway_outcome_unknown_returns_the_key_and_the_batch_id(
        self, auth_client, gateway, batch_cache
    ):
        seen, replies = gateway
        replies.append(
            httpx.Response(
                202,
                json={
                    "batch_id": "batch-2",
                    "status": "outcome_unknown",
                    "error": "the batch may have been accepted",
                },
            )
        )

        response = auth_client.post(
            SUBMIT_URL, BODY, format="json", HTTP_IDEMPOTENCY_KEY="client-key-2"
        )

        assert response.status_code == status.HTTP_202_ACCEPTED
        result = response.json()["result"]
        assert result["status"] == "outcome_unknown"
        assert result["idempotency_key"] == "client-key-2"
        assert result["batch_id"] == "batch-2"
        assert seen == ["client-key-2"]
        batch_cache.set.assert_called_once_with(
            "agentcc_batch:batch-2", "org-idem-1", timeout=86400
        )

    @pytest.mark.parametrize(
        "reply",
        [
            # The gateway's own answer to a recovered panic: its error envelope.
            httpx.Response(
                500,
                json={
                    "error": {
                        "message": "internal server error",
                        "type": "server_error",
                        "param": None,
                        "code": "internal_error",
                    }
                },
            ),
            httpx.Response(500, text="Internal Server Error"),
            httpx.Response(502, text="proxy error"),
            httpx.Response(503, text="upstream connect error or disconnect"),
            httpx.Response(504, text="proxy error"),
        ],
        ids=["gateway-500-envelope", "500", "502", "503", "504"],
    )
    def test_a_5xx_that_is_not_a_refusal_returns_outcome_unknown_with_the_key(
        self, auth_client, gateway, reply
    ):
        seen, replies = gateway
        replies.append(reply)

        response = auth_client.post(
            SUBMIT_URL, BODY, format="json", HTTP_IDEMPOTENCY_KEY="client-key-4"
        )

        assert response.status_code == status.HTTP_202_ACCEPTED
        result = response.json()["result"]
        assert result["status"] == "outcome_unknown"
        assert result["idempotency_key"] == "client-key-4"
        assert "batch_id" not in result
        assert seen == ["client-key-4"]

    @pytest.mark.parametrize(
        "error",
        [
            httpx.ReadTimeout,
            httpx.WriteTimeout,
            httpx.ConnectTimeout,
            httpx.PoolTimeout,
            httpx.ReadError,
            httpx.WriteError,
            httpx.RemoteProtocolError,
        ],
        ids=[
            "read-timeout",
            "write-timeout",
            "connect-timeout",
            "pool-timeout",
            "read-reset",
            "write-reset",
            "dropped-connection",
        ],
    )
    def test_a_timeout_or_reset_returns_outcome_unknown_with_the_key(
        self, auth_client, gateway, error
    ):
        seen, replies = gateway
        replies.append(error)

        response = auth_client.post(
            SUBMIT_URL, BODY, format="json", HTTP_IDEMPOTENCY_KEY="client-key-11"
        )

        assert response.status_code == status.HTTP_202_ACCEPTED
        result = response.json()["result"]
        assert result["status"] == "outcome_unknown"
        assert result["idempotency_key"] == "client-key-11"
        assert seen == ["client-key-11"]

    def test_a_connection_that_could_not_be_opened_stays_an_error(
        self, auth_client, gateway
    ):
        # httpx.ConnectError: the connection was never opened, so nothing reached
        # the gateway (the mock transport records the key, then refuses).
        seen, replies = gateway
        replies.append(httpx.ConnectError)

        response = auth_client.post(
            SUBMIT_URL, BODY, format="json", HTTP_IDEMPOTENCY_KEY="client-key-12"
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "outcome_unknown" not in response.content.decode()
        assert seen == ["client-key-12"]

    @pytest.mark.parametrize(
        "reply",
        [
            httpx.Response(202),
            httpx.Response(202, json={}),
            httpx.Response(200, json={"status": "processing", "total": 1}),
            httpx.Response(202, json=[]),
        ],
        ids=["empty-body", "empty-object", "no-batch-id", "not-an-object"],
    )
    def test_a_success_without_a_batch_id_returns_outcome_unknown_with_the_key(
        self, auth_client, gateway, batch_cache, reply
    ):
        seen, replies = gateway
        replies.append(reply)

        response = auth_client.post(
            SUBMIT_URL, BODY, format="json", HTTP_IDEMPOTENCY_KEY="client-key-8"
        )

        assert response.status_code == status.HTTP_202_ACCEPTED
        result = response.json()["result"]
        assert result["status"] == "outcome_unknown"
        assert result["idempotency_key"] == "client-key-8"
        assert "batch_id" not in result
        assert seen == ["client-key-8"]
        batch_cache.set.assert_not_called()

    @pytest.mark.parametrize(
        "reply",
        [
            httpx.Response(503, text="upstream connect error or disconnect"),
            httpx.Response(503, text="<html><body>503 Service Unavailable</body>"),
            httpx.Response(503, json={"message": "Service Unavailable"}),
            httpx.Response(503, json={"error": ""}),
            httpx.Response(503, json={"error": "upstream unavailable"}),
            httpx.Response(503),
        ],
        ids=[
            "text",
            "html",
            "other-json",
            "empty-error",
            "other-error-text",
            "empty-body",
        ],
    )
    def test_a_proxy_503_returns_outcome_unknown_with_the_key(
        self, auth_client, gateway, reply
    ):
        seen, replies = gateway
        replies.append(reply)

        response = auth_client.post(
            SUBMIT_URL, BODY, format="json", HTTP_IDEMPOTENCY_KEY="client-key-9"
        )

        assert response.status_code == status.HTTP_202_ACCEPTED
        result = response.json()["result"]
        assert result["status"] == "outcome_unknown"
        assert result["idempotency_key"] == "client-key-9"
        assert "batch_id" not in result
        assert seen == ["client-key-9"]

    @pytest.mark.parametrize(
        "body",
        [
            {"error": "batch store unavailable, try again"},
            {
                "error": {
                    "message": "license verification unavailable",
                    "type": "server_error",
                    "param": None,
                    "code": "all_providers_unavailable",
                }
            },
        ],
        ids=["batch-store", "error-envelope"],
    )
    def test_the_gateways_own_503_stays_an_error(self, auth_client, gateway, body):
        seen, replies = gateway
        replies.append(httpx.Response(503, json=body))

        response = auth_client.post(
            SUBMIT_URL, BODY, format="json", HTTP_IDEMPOTENCY_KEY="client-key-10"
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert seen == ["client-key-10"]

    def test_a_cache_failure_after_a_submit_keeps_the_gateway_success(
        self, auth_client, gateway, batch_cache
    ):
        seen, replies = gateway
        replies.append(httpx.Response(202, json=ACCEPTED))
        batch_cache.set.side_effect = TimeoutError

        response = auth_client.post(
            SUBMIT_URL, BODY, format="json", HTTP_IDEMPOTENCY_KEY="client-key-5"
        )

        assert response.status_code == status.HTTP_200_OK
        assert response.json()["result"] == ACCEPTED
        assert response.json()["result"]["batch_id"] == "batch-1"
        assert seen == ["client-key-5"]
        batch_cache.set.assert_called_once()

    def test_a_cache_failure_after_an_outcome_unknown_returns_the_key(
        self, auth_client, gateway, batch_cache
    ):
        seen, replies = gateway
        replies.append(
            httpx.Response(
                202, json={"batch_id": "batch-3", "status": "outcome_unknown"}
            )
        )
        batch_cache.set.side_effect = TimeoutError

        response = auth_client.post(
            SUBMIT_URL, BODY, format="json", HTTP_IDEMPOTENCY_KEY="client-key-6"
        )

        assert response.status_code == status.HTTP_202_ACCEPTED
        result = response.json()["result"]
        assert result["status"] == "outcome_unknown"
        assert result["idempotency_key"] == "client-key-6"
        assert result["batch_id"] == "batch-3"
        assert seen == ["client-key-6"]

    def test_an_unreadable_gateway_answer_returns_outcome_unknown_with_the_key(
        self, auth_client, gateway
    ):
        seen, replies = gateway
        replies.append(httpx.Response(202, text="accepted, not json"))

        response = auth_client.post(
            SUBMIT_URL, BODY, format="json", HTTP_IDEMPOTENCY_KEY="client-key-7"
        )

        assert response.status_code == status.HTTP_202_ACCEPTED
        result = response.json()["result"]
        assert result["status"] == "outcome_unknown"
        assert result["idempotency_key"] == "client-key-7"
        assert seen == ["client-key-7"]

    def test_a_client_key_is_passed_through(self, auth_client, gateway):
        seen, replies = gateway
        replies.append(httpx.Response(202, json=ACCEPTED))

        response = auth_client.post(
            SUBMIT_URL, BODY, format="json", HTTP_IDEMPOTENCY_KEY="client key-1"
        )

        assert response.status_code == status.HTTP_200_OK
        assert response.json()["result"] == ACCEPTED
        assert seen == ["client key-1"]

    def test_each_submission_without_a_key_gets_its_own(self, auth_client, gateway):
        seen, replies = gateway
        replies.extend(
            [httpx.Response(202, json=ACCEPTED), httpx.Response(202, json=ACCEPTED)]
        )

        for _ in range(2):
            response = auth_client.post(SUBMIT_URL, BODY, format="json")
            assert response.status_code == status.HTTP_200_OK

        assert len(seen) == 2
        assert all(seen)
        assert seen[0] != seen[1]

    @pytest.mark.parametrize("key", ["k" * 256, "tab\tkey", "café"])
    def test_an_invalid_key_is_refused_and_not_sent(self, auth_client, gateway, key):
        seen, _ = gateway

        response = auth_client.post(
            SUBMIT_URL, BODY, format="json", HTTP_IDEMPOTENCY_KEY=key
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert seen == []

    @pytest.mark.parametrize(
        "reply",
        [
            # A 408 in the gateway's error-envelope shape.
            httpx.Response(
                408,
                json={
                    "error": {
                        "message": "request timeout",
                        "type": "timeout_error",
                        "param": None,
                        "code": "request_timeout",
                    }
                },
            ),
            httpx.Response(408, text="408 Request Time-out"),
            httpx.Response(408, json={"error": "request timeout"}),
            httpx.Response(408),
        ],
        ids=["gateway-envelope", "proxy-text", "proxy-json", "empty"],
    )
    def test_a_408_returns_outcome_unknown_with_the_key(
        self, auth_client, gateway, reply
    ):
        # A request timeout may come after the request was passed on to the
        # gateway, so the batch may have been accepted.
        seen, replies = gateway
        replies.append(reply)

        response = auth_client.post(
            SUBMIT_URL, BODY, format="json", HTTP_IDEMPOTENCY_KEY="client-key-12"
        )

        assert response.status_code == status.HTTP_202_ACCEPTED
        result = response.json()["result"]
        assert result["status"] == "outcome_unknown"
        assert result["idempotency_key"] == "client-key-12"
        assert "batch_id" not in result
        assert seen == ["client-key-12"]

    @pytest.mark.parametrize("code", [400, 401, 403, 404, 409, 422, 429])
    def test_a_gateway_refusal_stays_an_error(self, auth_client, gateway, code):
        seen, replies = gateway
        replies.append(httpx.Response(code, json={"error": "refused"}))

        response = auth_client.post(
            SUBMIT_URL, BODY, format="json", HTTP_IDEMPOTENCY_KEY="client-key-3"
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "outcome_unknown" not in response.content.decode()
        assert seen == ["client-key-3"]
