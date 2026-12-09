"""The tools on a member's own account at a per-person (sign-in) MCP server,
as the drawer's Try a tool lists them right after sign-in:
``GET /agentcc/mcp/connect/{server_id}/tools/``.

The gateway's organization tool list never holds a per-person server's tools,
so the console reads them through the gateway's connection probe with the
member's own token. Connections are made through the real connect flow against
``FakeVendor``; the probe is answered in place. No test reaches a network.
"""

from unittest.mock import patch

import pytest
from django.test import Client

from agentcc.services import gateway_client
from agentcc.services import mcp_upstream_oauth as connect
from agentcc.services.gateway_admin import mcp_probe
from agentcc.tests.mcp_upstream_oauth_helpers import (
    ADMIN_TOKEN,
    CALLBACK,
    CALLBACK_PATH,
    CONSOLE,
    INTERNAL_SECRET,
    ISSUER,
    SERVER_ID,
    SERVER_URL,
    START,
    FakeVendor,
    member,
    seed_config,
)

pytestmark = pytest.mark.django_db

TOOLS = "/agentcc/mcp/connect/{}/tools/"
HASH = "a" * 64


@pytest.fixture(autouse=True)
def _settings(settings, monkeypatch):
    settings.AGENTCC_MCP_CONNECT_CALLBACK_URL = CALLBACK
    settings.AGENTCC_MCP_CONNECT_CONSOLE_URL = CONSOLE
    monkeypatch.setenv(connect.INTERNAL_SECRET_ENV, INTERNAL_SECRET)
    monkeypatch.setattr(gateway_client, "AGENTCC_ADMIN_TOKEN", ADMIN_TOKEN)


@pytest.fixture
def vendor():
    fake = FakeVendor()
    with patch.object(connect.mcp_safe_fetch, "fetch", fake.fetch):
        yield fake


@pytest.fixture(autouse=True)
def purges():
    with patch.object(connect.gateway_credentials, "purge", lambda *a, **k: True):
        yield


@pytest.fixture
def config(organization, user):
    config = seed_config(
        organization,
        {
            SERVER_ID: {
                "url": SERVER_URL,
                "transport": "http",
                "credential": {"mode": "per_user"},
            },
            "shared-one": {
                "url": "https://mcp.shared.example/mcp",
                "transport": "http",
                "credential": {"mode": "shared"},
            },
        },
    )
    config.mcp["enabled"] = True
    config.save(update_fields=["mcp"])
    return config


class Probe:
    """The gateway's probe, answered in place; records what it was asked."""

    def __init__(self, answer):
        self.answer = answer
        self.calls = []

    def __call__(self, org_id, url, **kwargs):
        self.calls.append({"org_id": org_id, "url": url, **kwargs})
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


def _listed(*tools):
    return {
        "ok": True,
        "tools": list(tools),
        "tool_count": len(tools),
        "tools_hash": HASH,
        "era": "2025-06-18",
    }


ECHO = {
    "name": "echo",
    "title": "Echo",
    "description": "Echoes the text back.",
    "read_only_hint": True,
}
DELETE = {"name": "delete_note", "description": "Deletes a note."}


def _connect(client, vendor):
    response = client.post(START.format(SERVER_ID), {}, format="json")
    assert response.status_code == 200, response.json()
    url = response.json()["result"]["authorize_url"]
    (name,) = [n for n in response.cookies if n.startswith(connect.COOKIE_PREFIX)]
    browser = Client()
    browser.cookies[name] = response.cookies[name].value
    code, state = vendor.authorize(url)
    page = browser.get(CALLBACK_PATH, {"code": code, "state": state, "iss": ISSUER})
    assert page.status_code == 200, page.content


def _get(client, probe, server_id=SERVER_ID):
    with patch.object(mcp_probe, "probe", probe):
        return client.get(TOOLS.format(server_id))


def test_a_signed_in_member_reads_the_tools_on_their_own_account(
    auth_client, config, vendor
):
    _connect(auth_client, vendor)
    probe = Probe(_listed(ECHO, DELETE))

    response = _get(auth_client, probe)

    assert response.status_code == 200, response.content
    result = response.json()["result"]
    assert result["server_id"] == SERVER_ID
    assert [t["name"] for t in result["tools"]] == ["echo", "delete_note"]
    echo, delete = result["tools"]
    assert (echo["title"], echo["description"]) == ("Echo", "Echoes the text back.")
    assert (echo["read_only"], echo["destructive"]) == (True, False)
    assert (delete["read_only"], delete["destructive"]) == (False, True)
    # The probe listed the server the member signed in to, with their token
    # as a bearer credential; the answer carries no token.
    (call,) = probe.calls
    assert call["url"] == SERVER_URL
    assert call["auth"]["type"] == "bearer"
    assert call["auth"]["value"]
    assert call["auth"]["value"] not in response.content.decode()
    assert response["Cache-Control"] == "no-store"


def test_a_member_who_has_not_signed_in_is_told_to_sign_in(
    auth_client, config, vendor
):
    probe = Probe(_listed(ECHO))

    response = _get(auth_client, probe)

    assert response.status_code == 409, response.content
    assert response.json()["code"] == "signin_needed"
    assert probe.calls == []


def test_a_teammate_does_not_read_the_members_account(
    auth_client, organization, workspace, config, vendor
):
    _connect(auth_client, vendor)
    _, teammate = member(organization, workspace)
    probe = Probe(_listed(ECHO))

    response = _get(teammate, probe)

    assert response.status_code == 409, response.content
    assert response.json()["code"] == "signin_needed"
    assert probe.calls == []


def test_a_token_the_app_refuses_asks_for_a_new_sign_in(auth_client, config, vendor):
    _connect(auth_client, vendor)
    probe = Probe({"ok": False, "error": "auth_required"})

    response = _get(auth_client, probe)

    assert response.status_code == 409, response.content
    assert response.json()["code"] == "signin_needed"


def test_a_listing_that_fails_says_so_with_its_own_code(auth_client, config, vendor):
    _connect(auth_client, vendor)
    probe = Probe({"ok": False, "error": "upstream_timeout"})

    response = _get(auth_client, probe)

    assert response.status_code == 502, response.content
    assert response.json()["code"] == "connector_tool_listing_failed"


def test_a_shared_server_is_not_read_as_a_members_account(
    auth_client, config, vendor
):
    probe = Probe(_listed(ECHO))

    response = _get(auth_client, probe, "shared-one")

    assert response.status_code == 400, response.content
    assert response.json()["code"] == "server_not_per_user"
    assert probe.calls == []
