"""Batch calls tell the gateway which organization a batch belongs to, and are
never made without one."""

from functools import partial

import httpx
import pytest

from agentcc.services.gateway_client import GatewayClient, GatewayClientError

CALLS = [
    lambda client, owner: client.submit_batch([{"model": "m"}], 2, owner=owner),
    lambda client, owner: client.get_batch("batch-1", owner=owner),
    lambda client, owner: client.cancel_batch("batch-1", owner=owner),
]
IDS = ["submit", "get", "cancel"]


@pytest.mark.unit
@pytest.mark.parametrize("call", CALLS, ids=IDS)
def test_batch_calls_send_the_owner_header(monkeypatch, call):
    seen = []

    def transport(request):
        seen.append(request.headers.get("X-Agentcc-Batch-Owner"))
        return httpx.Response(200, json={"batch_id": "batch-1"})

    monkeypatch.setattr(
        httpx, "Client", partial(httpx.Client, transport=httpx.MockTransport(transport))
    )
    call(GatewayClient("http://gateway.test", "admin-token"), "org-a")

    assert seen == ["org-a"]


@pytest.mark.unit
@pytest.mark.parametrize("owner", [None, ""])
@pytest.mark.parametrize("call", CALLS, ids=IDS)
def test_batch_calls_without_an_owner_are_not_sent(monkeypatch, call, owner):
    sent = []

    def transport(request):
        sent.append(request)
        return httpx.Response(200, json={})

    monkeypatch.setattr(
        httpx, "Client", partial(httpx.Client, transport=httpx.MockTransport(transport))
    )
    with pytest.raises(GatewayClientError):
        call(GatewayClient("http://gateway.test", "admin-token"), owner)

    assert sent == []
