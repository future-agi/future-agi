"""GatewayClient sends each batch route the caller scope the gateway reads.

A submission names its organization in the owner header. A read or cancel by
the admin token names it as the org_id query parameter, beside batch_id.
"""

from functools import partial

import httpx
import pytest

from agentcc.services.gateway_client import GatewayClient


def _send_through(monkeypatch, call):
    seen = []

    def transport(request):
        seen.append(request)
        return httpx.Response(200, json={"batch_id": "batch-1"})

    monkeypatch.setattr(
        httpx, "Client", partial(httpx.Client, transport=httpx.MockTransport(transport))
    )
    call(GatewayClient("http://gateway.test", "admin-token"))
    return seen


@pytest.mark.unit
@pytest.mark.parametrize(
    ("kwargs", "expected_owner"),
    [({}, None), ({"owner": ""}, None), ({"owner": "org-a"}, "org-a")],
    ids=["omitted", "empty", "explicit"],
)
def test_submit_sends_the_owner_header_only_for_an_explicit_owner(
    monkeypatch, kwargs, expected_owner
):
    (request,) = _send_through(
        monkeypatch, lambda client: client.submit_batch([{"model": "m"}], 2, **kwargs)
    )

    assert request.headers["Authorization"] == "Bearer admin-token"
    assert request.headers.get("X-Agentcc-Batch-Owner") == expected_owner


LOOKUPS = [
    (
        "GET",
        "/-/batches/batch-1",
        lambda client, **kwargs: client.get_batch("batch-1", **kwargs),
    ),
    (
        "POST",
        "/-/batches/batch-1/cancel",
        lambda client, **kwargs: client.cancel_batch("batch-1", **kwargs),
    ),
]


@pytest.mark.unit
@pytest.mark.parametrize(("method", "path", "call"), LOOKUPS, ids=["get", "cancel"])
def test_get_and_cancel_name_the_organization_as_org_id_with_the_admin_token(
    monkeypatch, method, path, call
):
    (request,) = _send_through(monkeypatch, lambda client: call(client, org_id="org-a"))

    assert (request.method, request.url.path) == (method, path)
    assert dict(request.url.params) == {"batch_id": "batch-1", "org_id": "org-a"}
    assert request.headers["Authorization"] == "Bearer admin-token"
    assert "X-Agentcc-Batch-Owner" not in request.headers


@pytest.mark.unit
@pytest.mark.parametrize(("method", "path", "call"), LOOKUPS, ids=["get", "cancel"])
@pytest.mark.parametrize("kwargs", [{}, {"org_id": ""}], ids=["omitted", "empty"])
def test_get_and_cancel_without_an_organization_send_only_batch_id(
    monkeypatch, method, path, call, kwargs
):
    (request,) = _send_through(monkeypatch, lambda client: call(client, **kwargs))

    assert (request.method, request.url.path) == (method, path)
    assert dict(request.url.params) == {"batch_id": "batch-1"}
    assert request.headers["Authorization"] == "Bearer admin-token"
    assert "X-Agentcc-Batch-Owner" not in request.headers
