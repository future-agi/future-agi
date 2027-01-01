"""/agentcc/connectors/servers/{server_id}/webhooks/: who may set up the
webhooks of a connected app, and what leaves the API."""

import base64
import hashlib
import hmac
import json
import time
from unittest.mock import patch

import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from accounts.services.offboarding import offboard_organization_member
from agentcc.models.mcp_credential import AgentccMCPCredential
from agentcc.models.org_config import AgentccOrgConfig
from agentcc.services import connector_webhooks, gateway_client, mcp_connection_cleanup
from agentcc.services import mcp_upstream_oauth as connect
from agentcc.services.credential_manager import encrypt_token
from agentcc.services.gateway_admin import mcp_credentials as purge_api
from agentcc.services.gateway_client import GatewayClientError
from agentcc.tests.mcp_upstream_oauth_helpers import (
    ADMIN_TOKEN,
    INTERNAL_SECRET,
    member,
)
from agentcc.tests.test_mcp_credentials_support_session import _support_client
from tfc.constants.levels import Level

pytestmark = pytest.mark.django_db

URL = "/agentcc/connectors/servers/{}/webhooks/"
EVENT = "checkout.session.completed"
GENERATED = "a" * 64
VENDOR_SECRET = "whsec_test_12345"
PATH = "/v1/connectors/triggers/ABCDEFGHIJKLMNOPQRSTUVWXYZ"


class Gateway:
    """The gateway's admin API, at the one function every call goes through."""

    def __init__(self):
        self.calls = []
        self.error = None
        self.row = {
            "event": EVENT,
            "description": "A checkout is done.",
            "webhookUrl": "https://gateway.example.com" + PATH,
            "webhookPath": PATH,
            "signsUrl": False,
            "secretMode": "generated",
            "hasVendorSecret": False,
            "vendorIssued": True,
            "health": {"triggers": 2, "lastReceivedAt": "2026-12-31T10:00:00Z"},
        }

    def request(self, method, path, **kwargs):
        self.calls.append((method, path, kwargs))
        if self.error:
            raise GatewayClientError("Gateway returned: private detail", **self.error)
        if path.endswith(("/reveal", "/rotate")):
            return {"event": EVENT, "secret": GENERATED}
        if method == "PUT":
            self.row.update(
                secretMode="vendor",
                hasVendorSecret=True,
                vendorSecretSetAt="2026-12-31T10:00:00Z",
            )
        return {"connectorId": "stripe", "events": [self.row]}


@pytest.fixture(autouse=True)
def gateway(monkeypatch):
    monkeypatch.setenv(connect.INTERNAL_SECRET_ENV, INTERNAL_SECRET)
    monkeypatch.setenv("AGENTCC_MCP_UPSTREAM_OAUTH_ENABLED", "true")
    monkeypatch.setenv("AGENTCC_GATEWAY_PUBLIC_URL", "https://shown.example.com/")
    monkeypatch.setattr(gateway_client, "AGENTCC_ADMIN_TOKEN", ADMIN_TOKEN)
    fake = Gateway()
    with patch.object(
        gateway_client.GatewayClient,
        "_request",
        lambda _self, method, path, **kwargs: fake.request(method, path, **kwargs),
    ):
        yield fake


@pytest.fixture
def config(organization):
    return AgentccOrgConfig.no_workspace_objects.create(
        organization=organization,
        version=1,
        is_active=True,
        mcp={
            "enabled": True,
            "servers": {
                "stripe": {
                    "url": "https://mcp.stripe.example/mcp",
                    "credential": {"mode": "shared", "state": "active"},
                },
                "own": {
                    "url": "https://mcp.own.example/mcp",
                    "credential": {"mode": "per_user"},
                },
            },
        },
    )


@pytest.fixture
def admin(organization, workspace, config):
    return member(organization, workspace, level=Level.ADMIN)


@pytest.fixture
def person(organization, workspace, config):
    return member(organization, workspace)


def _own_account(organization, user):
    return AgentccMCPCredential.objects.create(
        organization=organization,
        server_id="own",
        scope=AgentccMCPCredential.Scope.USER,
        user=user,
        kind=AgentccMCPCredential.Kind.OAUTH,
        origin="https://mcp.own.example",
        encrypted_secret=encrypt_token("fake-access"),
        status=AgentccMCPCredential.Status.ACTIVE,
    )


def _changes(client, server_id):
    """Every request that changes or reveals something."""
    url = URL.format(server_id)
    body = {"event": EVENT}
    return [
        client.post(url + "reveal/", body, format="json"),
        client.post(url + "rotate/", body, format="json"),
        client.put(
            url + "vendor-secret/", {**body, "secret": VENDOR_SECRET}, format="json"
        ),
        client.delete(f"{url}vendor-secret/?event={EVENT}"),
    ]


def test_an_admin_sets_up_the_organizations_webhook(organization, admin, gateway):
    _user, client = admin
    root = f"/-/orgs/{organization.pk}/connectors/stripe/webhook-setup"

    listed = client.get(URL.format("stripe"))
    assert listed.status_code == 200
    assert listed["Cache-Control"] == "no-store"
    assert listed.json()["result"] == {
        "server_id": "stripe",
        "personal": False,
        "can_manage": True,
        "events": [
            {
                "event": EVENT,
                "description": "A checkout is done.",
                "webhook_url": "https://gateway.example.com" + PATH,
                "secret_mode": "generated",
                "has_vendor_secret": False,
                "vendor_secret_set_at": None,
                "vendor_issued": True,
                "health": {
                    "triggers": 2,
                    "last_received_at": "2026-12-31T10:00:00Z",
                    "last_fired_at": None,
                    "last_status": None,
                },
            }
        ],
    }

    shown, rotated, stored, cleared = _changes(client, "stripe")
    for answer in (shown, rotated):
        assert answer.status_code == 200
        assert answer["Cache-Control"] == "no-store"
        assert answer.json()["result"] == {"event": EVENT, "secret": GENERATED}
    assert stored.status_code == cleared.status_code == 200
    assert stored.json()["result"]["events"][0]["has_vendor_secret"] is True
    for answer in (listed, shown, rotated, stored, cleared):
        assert VENDOR_SECRET not in answer.content.decode()

    assert [
        (method, path, sent["json_body"]) for method, path, sent in gateway.calls
    ] == [
        ("GET", root, None),
        ("POST", root + "/reveal", {"event": EVENT}),
        ("POST", root + "/rotate", {"event": EVENT}),
        ("PUT", root + "/vendor-secret", {"event": EVENT, "secret": VENDOR_SECRET}),
        ("POST", root + "/vendor-secret/clear", {"event": EVENT}),
    ]
    assert all(sent["extra_headers"] is None for _, _, sent in gateway.calls)


def test_a_member_looks_at_the_organizations_webhook_and_changes_nothing(
    person, gateway
):
    _user, client = person
    listed = client.get(URL.format("stripe"))
    assert listed.status_code == 200
    assert listed.json()["result"]["can_manage"] is False
    for answer in _changes(client, "stripe"):
        assert answer.status_code == 403
        assert answer.json()["code"] == "not_admin"
        assert answer["Cache-Control"] == "no-store"
    assert len(gateway.calls) == 1


def test_a_personal_webhook_is_only_its_owners(organization, person, admin, gateway):
    user, client = person
    for connected in (False, True):
        if connected:
            _own_account(organization, user)
        listed = client.get(URL.format("own"))
        assert listed.status_code == (200 if connected else 409)
    assert listed.json()["result"]["personal"] is True
    assert listed.json()["result"]["can_manage"] is True
    assert [answer.status_code for answer in _changes(client, "own")] == [200] * 4

    # The gateway learns for whom from a token that only the two of us can make.
    token = gateway.calls[0][2]["extra_headers"]["X-Agentcc-Trigger-Actor-Token"]
    version, payload, signature = token.split(".")
    key = HKDF(
        hashes.SHA256(),
        32,
        b"agentcc-connector-trigger-actor-scope",
        b"agentcc-connector-trigger-actor-scope/v1",
    ).derive(INTERNAL_SECRET.encode())
    digest = hmac.new(key, f"{version}.{payload}".encode(), hashlib.sha256).digest()
    assert base64.urlsafe_b64decode(signature + "=") == digest
    claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    assert claims.pop("exp") - time.time() <= 60
    assert claims == {"org": str(organization.pk), "actor": str(user.pk)}

    # An Owner or Admin has no part in another person's account.
    before = len(gateway.calls)
    _admin, admin_client = admin
    for answer in [admin_client.get(URL.format("own")), *_changes(admin_client, "own")]:
        assert answer.status_code == 409
        assert answer.json()["code"] == "connector_not_connected"
    assert len(gateway.calls) == before


def test_another_organization_and_unknown_connections_answer_404(admin, gateway):
    _user, client = admin
    for server_id in ("missing", "not a server"):
        answers = [client.get(URL.format(server_id)), *_changes(client, server_id)]
        assert {answer.status_code for answer in answers} == {404}
    assert gateway.calls == []


def test_a_support_session_reveals_and_changes_nothing(admin, workspace, gateway):
    user, _client = admin
    client = _support_client(user, workspace)
    assert client.get(URL.format("stripe")).status_code == 200
    for answer in _changes(client, "stripe"):
        assert answer.status_code == 403
        assert answer.json()["code"] == "support_session"
    assert len(gateway.calls) == 1


@pytest.mark.parametrize(
    ("error", "status", "code"),
    [
        ({"status_code": 409, "error_code": "connector_not_connected"}, 409, None),
        ({"status_code": 409, "error_code": "webhook_secret_vendor_issued"}, 409, None),
        ({"status_code": 400, "error_code": "webhook_secret_invalid"}, 400, None),
        ({"status_code": 400, "error_code": "event_unknown"}, 400, None),
        (
            {"status_code": 404, "error_code": "trigger_not_found"},
            409,
            "connector_not_connected",
        ),
        # An older gateway without the route, and one that is down.
        ({"status_code": 404}, 503, "webhook_setup_unavailable"),
        ({"status_code": None}, 503, "webhook_setup_unavailable"),
    ],
)
def test_the_gateways_refusal_is_told_in_plain_words(
    admin, gateway, error, status, code
):
    gateway.error = error
    answer = admin[1].post(
        URL.format("stripe") + "reveal/", {"event": EVENT}, format="json"
    )
    assert answer.status_code == status
    assert answer.json()["code"] == (code or error["error_code"])
    assert "private detail" not in answer.content.decode()


def test_a_request_without_an_event_or_with_an_unknown_field_is_refused(admin, gateway):
    client, url = admin[1], URL.format("stripe")
    for body in ({}, {"event": EVENT, "org_id": "another"}):
        assert client.post(url + "reveal/", body, format="json").status_code == 400
    refused = client.put(
        url + "vendor-secret/",
        {"event": EVENT, "secret": "x" * 513},
        format="json",
    )
    assert refused.status_code == 400
    assert "x" * 20 not in refused.content.decode()
    assert gateway.calls == []


def test_the_address_when_the_gateway_was_not_told_its_own(gateway):
    row = {**gateway.row, "webhookUrl": ""}
    assert connector_webhooks._address(row) == "https://shown.example.com" + PATH
    # A vendor that signs the address: the gateway could not verify it.
    assert connector_webhooks._address({**row, "signsUrl": True}) is None


def test_ending_a_persons_account_tells_the_gateway_so(organization, person, gateway):
    user, _client = person
    row = _own_account(organization, user)
    with patch.object(connect, "_revoke_upstream", return_value=True):
        mcp_connection_cleanup.disconnect_user(organization, user, "own")
    assert gateway.calls[-1][2]["json_body"] == {
        "org_id": str(organization.pk),
        "server_id": "own",
        "user_id": str(user.pk),
        "disconnected": True,
    }
    row.refresh_from_db()
    assert row.gateway_purge_pending is False

    # A new sign-in only drops the cached token.
    purge_api.purge(str(organization.pk), "own", str(user.pk))
    assert "disconnected" not in gateway.calls[-1][2]["json_body"]


def test_a_member_who_leaves_takes_their_webhooks_along(
    organization, person, gateway, django_capture_on_commit_callbacks
):
    user, _client = person
    _own_account(organization, user)
    with django_capture_on_commit_callbacks(execute=True):
        offboard_organization_member(user, organization)
    assert [sent["json_body"] for _, _, sent in gateway.calls] == [
        {
            "org_id": str(organization.pk),
            "server_id": "own",
            "user_id": str(user.pk),
            "disconnected": True,
        }
    ]


@pytest.mark.parametrize(
    ("app_id", "provider_id", "delivery"),
    [("stripe", "agent-key", "webhook"), ("gmail", "futureagi-rest", "poll")],
)
def test_the_catalog_tells_the_console_which_apps_send_webhooks(
    admin, gateway, app_id, provider_id, delivery
):
    with patch.object(gateway_client.GatewayClient, "mcp_status", return_value={}):
        answer = admin[1].get(f"/agentcc/connectors/catalog/{app_id}/")
    assert answer.status_code == 200
    app = answer.json()["result"]
    provider = next(row for row in app["providers"] if row["id"] == provider_id)
    assert app["has_triggers"] is True
    assert {event["delivery"] for event in provider["triggers"]["events"]} == {delivery}
