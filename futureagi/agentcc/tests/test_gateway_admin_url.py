"""Every backend client of a gateway admin route (``/-/*``) calls the address the
gateway serves those routes on: ``AGENTCC_ADMIN_URL`` when one is set, else the
gateway's own internal URL, as an install without a separate admin address has.

The requests are captured at the HTTP transport, so each test sees the address
a call really goes to.
"""

from functools import partial

import httpx
import pytest

from agentcc.services import gateway_client
from agentcc.services.gateway_admin import credits as gateway_credits
from agentcc.services.gateway_admin import mcp as gateway_mcp
from agentcc.services.gateway_admin import (
    mcp_credentials,
    mcp_probe,
    mcp_revisions,
)
from agentcc.services.gateway_admin.base import GatewayAdminClient

pytestmark = pytest.mark.unit

GATEWAY_URL = "http://agentcc-gateway:8080"
ADMIN_URL = "http://agentcc-gateway:8081"
EXPLICIT_URL = "http://other-gateway:9090"

# One call of each client, the body the gateway answers it, and its path.
CALLS = [
    pytest.param(
        lambda: GatewayAdminClient().request("GET", "/-/mcp/status"),
        {},
        "/-/mcp/status",
        id="base",
    ),
    pytest.param(
        lambda: mcp_credentials.purge("org-1", "github"),
        {},
        "/-/mcp/credentials/purge",
        id="mcp-credentials",
    ),
    pytest.param(
        lambda: mcp_probe.probe("org-1", "https://mcp.example.com/mcp"),
        {"ok": True, "latency_ms": 1},
        "/-/mcp/probe",
        id="mcp-probe",
    ),
    pytest.param(
        lambda: gateway_mcp.list_tools("org-1"),
        {"tools": []},
        "/-/mcp/tools",
        id="mcp",
    ),
    pytest.param(
        lambda: mcp_revisions.list_revisions("org-1"),
        {"revisions": []},
        "/-/mcp/revisions",
        id="mcp-revisions",
    ),
    pytest.param(
        lambda: gateway_credits.get_credits("org-1"),
        {"granted_total_micros": 0},
        "/-/orgs/org-1/credits",
        id="credits-read",
    ),
    pytest.param(
        lambda: gateway_credits.put_granted(
            "org-1",
            granted_total_micros=1,
            version=1,
            settled_spend_floor_micros=0,
        ),
        {"granted_total_micros": 1},
        "/-/orgs/org-1/credits/granted",
        id="credits-grant",
    ),
    pytest.param(
        lambda: gateway_client.get_gateway_client().account_pools_request(
            "GET", "/-/account-pools"
        ),
        {"accounts": []},
        "/-/account-pools",
        id="account-pools",
    ),
]


@pytest.fixture
def capture(monkeypatch):
    """``capture(body)`` answers every request ``body`` and records it."""

    def install(body):
        sent = []

        def transport(request):
            sent.append(request)
            return httpx.Response(200, json=body)

        monkeypatch.setattr(
            httpx,
            "Client",
            partial(httpx.Client, transport=httpx.MockTransport(transport)),
        )
        return sent

    return install


@pytest.fixture
def configure(monkeypatch):
    """``configure(admin_url)`` sets the gateway's addresses; "" sets no admin
    URL."""

    def install(admin_url):
        monkeypatch.setenv("AGENTCC_GATEWAY_INTERNAL_URL", GATEWAY_URL)
        monkeypatch.setattr(gateway_client, "AGENTCC_GATEWAY_INTERNAL_URL", GATEWAY_URL)
        if admin_url:
            monkeypatch.setenv("AGENTCC_ADMIN_URL", admin_url)
        else:
            monkeypatch.delenv("AGENTCC_ADMIN_URL", raising=False)
        monkeypatch.setattr(gateway_client, "AGENTCC_ADMIN_URL", admin_url)
        monkeypatch.setattr(gateway_client, "AGENTCC_ADMIN_TOKEN", "admin-token")

    return install


def _addresses(sent):
    return [str(request.url).split("?")[0] for request in sent]


@pytest.mark.parametrize(("call", "body", "path"), CALLS)
def test_admin_calls_go_to_the_admin_url(call, body, path, capture, configure):
    configure(ADMIN_URL)
    sent = capture(body)

    call()

    assert _addresses(sent) == [ADMIN_URL + path]


@pytest.mark.parametrize(("call", "body", "path"), CALLS)
def test_admin_calls_stay_on_the_gateway_url_without_an_admin_url(
    call, body, path, capture, configure
):
    configure("")
    sent = capture(body)

    call()

    assert _addresses(sent) == [GATEWAY_URL + path]


@pytest.mark.parametrize(
    "client_class", [GatewayAdminClient, gateway_credits.GatewayAdminClient]
)
def test_an_explicit_base_url_wins_over_the_admin_url(client_class, capture, configure):
    configure(ADMIN_URL)
    sent = capture({})

    client_class(base_url=EXPLICIT_URL).request("GET", "/-/config")

    assert _addresses(sent) == [EXPLICIT_URL + "/-/config"]


def test_credits_without_an_admin_url_follow_the_settings_gateway_url(
    settings, capture, configure
):
    configure("")
    settings.AGENTCC_GATEWAY_INTERNAL_URL = EXPLICIT_URL
    sent = capture({})

    gateway_credits.get_credits("org-1")

    assert _addresses(sent) == [EXPLICIT_URL + "/-/orgs/org-1/credits"]
