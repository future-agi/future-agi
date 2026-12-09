# ruff: noqa: F811 -- pytest fixtures are imported from test_connector_mcp_oauth_app and injected by parameter name.
"""A registration at sign-in goes only to the host the admin confirmed.

The admin's dynamic-registration confirmation names the registration host
(``connector_mcp_oauth_app.configure``). A registration at sign-in start, the
first one or a re-registration after the vendor forgot our client, is a POST
the admin never saw if discovery has moved the endpoint to another host since:
it is refused, and nothing is sent. Every vendor here is ``FakeVendor``.
"""

from datetime import timedelta
from unittest.mock import patch

import pytest
from django.utils import timezone

from agentcc.models.mcp_upstream_oauth import (
    AgentccMCPConnectState,
    AgentccMCPUpstreamClient,
)
from agentcc.services import gateway_client, mcp_safe_fetch
from agentcc.services import mcp_upstream_oauth as connect
from agentcc.tests.mcp_upstream_oauth_helpers import (
    ADMIN_TOKEN,
    INTERNAL_SECRET,
    START,
)
from agentcc.tests.test_connector_catalog import _ok
from agentcc.tests.test_connector_mcp_oauth_app import (  # noqa: F401 (fixtures)
    APP,
    ROOT,
    SECRET,
    body,
    bundle,
    drift_free,
    probe_budget,
    pushes,
    setup_oauth,
)
from agentcc.tests.test_mcp_upstream_oauth import _query

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.usefixtures("setup_oauth", "drift_free", "probe_budget"),
]

OTHER = "https://register.other.example/register"
ASK = "Ask an admin to set up Slate Docs sign-in again"


@pytest.fixture(autouse=True)
def _gateway(monkeypatch):
    monkeypatch.setenv(connect.INTERNAL_SECRET_ENV, INTERNAL_SECRET)
    monkeypatch.setattr(gateway_client, "AGENTCC_ADMIN_TOKEN", ADMIN_TOKEN)
    monkeypatch.setattr(
        connect.gateway_credentials, "purge", lambda *args, **kwargs: True
    )


def _hosts():
    from agentcc.models.mcp_upstream_oauth import AgentccMCPRegistrationHost

    return AgentccMCPRegistrationHost.objects


def _signed_up(auth_client):
    _ok(auth_client.post(ROOT, body(), format="json"), 201)


def _start(auth_client):
    return auth_client.post(START.format(APP), {}, format="json")


def _forgotten(vendor):
    stale = AgentccMCPUpstreamClient.objects.get()
    AgentccMCPUpstreamClient.objects.filter(pk=stale.pk).update(
        registered_at=timezone.now() - timedelta(days=30)
    )
    vendor.forget(stale.client_id)
    return stale


def _posts(vendor):
    seen = []
    real = vendor.fetch

    def spy(url, **kwargs):
        if kwargs.get("method") == "POST":
            seen.append(url)
        return real(url, **kwargs)

    return seen, patch.object(mcp_safe_fetch, "fetch", spy)


def _refused(response):
    assert response.status_code == 409, response.content
    assert response.json()["code"] == "registration_host_changed"
    assert ASK in response.json()["message"]


def test_the_confirmed_host_is_stored_with_the_setup(auth_client, user):
    _signed_up(auth_client)
    (row,) = _hosts().filter(organization=user.organization, server_id=APP)
    assert row.host == "auth.vendor.example"


def test_the_same_host_re_registers_once(auth_client, setup_oauth):
    vendor = setup_oauth
    _signed_up(auth_client)
    stale = _forgotten(vendor)
    response = _start(auth_client)
    assert response.status_code == 200, response.content
    fresh = _query(response.json()["result"]["authorize_url"])["client_id"]
    assert fresh != stale.client_id
    assert len(vendor.registrations) == 2


def test_another_host_is_refused_and_nothing_is_sent(auth_client, setup_oauth):
    vendor = setup_oauth
    _signed_up(auth_client)
    stale = _forgotten(vendor)
    vendor.registration_endpoint = OTHER
    seen, patched = _posts(vendor)
    with patched:
        response = _start(auth_client)
    _refused(response)
    assert seen == []
    assert len(vendor.registrations) == 1
    # The stored client is kept for the day the right host answers again.
    assert AgentccMCPUpstreamClient.objects.get().client_id == stale.client_id
    assert AgentccMCPConnectState.objects.count() == 0


def test_another_port_on_the_same_host_is_refused(auth_client, setup_oauth):
    vendor = setup_oauth
    _signed_up(auth_client)
    _forgotten(vendor)
    vendor.registration_endpoint = "https://auth.vendor.example:8443/register"
    seen, patched = _posts(vendor)
    with patched:
        response = _start(auth_client)
    _refused(response)
    assert seen == []


def test_a_first_registration_at_another_host_is_refused_too(auth_client, setup_oauth):
    vendor = setup_oauth
    _signed_up(auth_client)
    AgentccMCPUpstreamClient.objects.all().delete()
    vendor.registration_endpoint = OTHER
    seen, patched = _posts(vendor)
    with patched:
        response = _start(auth_client)
    _refused(response)
    assert seen == []
    assert len(vendor.registrations) == 1


def test_a_setup_that_stored_no_host_is_refused(auth_client, setup_oauth):
    vendor = setup_oauth
    _signed_up(auth_client)
    stale = _forgotten(vendor)
    _hosts().all().delete()
    seen, patched = _posts(vendor)
    with patched:
        response = _start(auth_client)
    _refused(response)
    assert seen == []
    assert AgentccMCPUpstreamClient.objects.get().client_id == stale.client_id


def test_a_setup_without_a_stored_host_still_signs_in_with_a_known_client(
    auth_client, setup_oauth
):
    vendor = setup_oauth
    _signed_up(auth_client)
    stored = AgentccMCPUpstreamClient.objects.get().client_id
    _hosts().all().delete()
    response = _start(auth_client)
    assert response.status_code == 200
    assert _query(response.json()["result"]["authorize_url"])["client_id"] == stored
    assert len(vendor.registrations) == 1


def test_a_first_sign_in_with_no_stored_host_registers_nothing(
    auth_client, setup_oauth
):
    vendor = setup_oauth
    _signed_up(auth_client)
    AgentccMCPUpstreamClient.objects.all().delete()
    _hosts().all().delete()
    response = _start(auth_client)
    _refused(response)
    assert len(vendor.registrations) == 1


def test_a_manual_client_is_unchanged(auth_client, setup_oauth):
    vendor = setup_oauth
    vendor.confidential = {"synthetic-client": SECRET}
    data = body(
        registration="manual", client_id="synthetic-client", client_secret=SECRET
    )
    data.pop("confirm_registration")
    _ok(auth_client.post(ROOT, data, format="json"), 201)
    assert not _hosts().exists()
    vendor.registration_endpoint = OTHER
    response = _start(auth_client)
    assert response.status_code == 200, response.content
    assert _query(response.json()["result"]["authorize_url"])["client_id"] == (
        "synthetic-client"
    )
    assert vendor.registrations == []


# The longest DNS name (253 characters, labels of at most 63) with the largest
# port: what a confirmation binds is the host and its port, up to 259 characters.
LONGEST_HOST = ".".join(["a" * 63, "b" * 63, "c" * 63, "d" * 61])


def test_the_longest_host_with_a_port_is_stored_whole(user):
    from types import SimpleNamespace

    assert len(LONGEST_HOST) == 253
    found = SimpleNamespace(
        registration_endpoint=f"https://{LONGEST_HOST}:65535/register"
    )
    connect.confirm_registration_host(user.organization, APP, found, user)
    (row,) = _hosts().filter(organization=user.organization, server_id=APP)
    assert row.host == f"{LONGEST_HOST}:65535"
    assert len(row.host) == 259
