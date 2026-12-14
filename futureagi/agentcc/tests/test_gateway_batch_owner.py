"""GatewayClient preserves the same caller scope on all three batch routes."""

from functools import partial

import httpx
import pytest

from agentcc.services.gateway_client import GatewayClient

CALLS = [
    lambda client, **kwargs: client.submit_batch([{"model": "m"}], 2, **kwargs),
    lambda client, **kwargs: client.get_batch("batch-1", **kwargs),
    lambda client, **kwargs: client.cancel_batch("batch-1", **kwargs),
]
IDS = ["submit", "get", "cancel"]


@pytest.mark.unit
@pytest.mark.parametrize("call", CALLS, ids=IDS)
@pytest.mark.parametrize(
    ("kwargs", "expected_owner"),
    [({}, None), ({"owner": ""}, None), ({"owner": "org-a"}, "org-a")],
    ids=["omitted", "empty", "explicit"],
)
def test_batch_calls_send_the_owner_header_only_for_an_explicit_owner(
    monkeypatch, call, kwargs, expected_owner
):
    seen = []

    def transport(request):
        seen.append(
            (
                request.headers["Authorization"],
                request.headers.get("X-Agentcc-Batch-Owner"),
            )
        )
        return httpx.Response(200, json={"batch_id": "batch-1"})

    monkeypatch.setattr(
        httpx, "Client", partial(httpx.Client, transport=httpx.MockTransport(transport))
    )
    call(GatewayClient("http://gateway.test", "admin-token"), **kwargs)

    assert seen == [("Bearer admin-token", expected_owner)]
