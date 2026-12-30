"""Integration and unit tests for PR-B personal keys, internal upstream tokens,
shared OAuth accounts, cancellation fencing, key rotation MCP migration,
key permissions, and Microsoft connect gate boundaries.
"""

from datetime import timedelta
from unittest.mock import patch

import pytest
from django.test import Client, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.models import Organization
from accounts.models.totp_device import UserTOTPDevice
from accounts.services.token_service import issue_tokens
from accounts.tests.waitlist_fixtures import waitlist_on  # noqa: F401
from agentcc.key_permissions import explicit_scope_matches
from agentcc.models.api_key import AgentccAPIKey
from agentcc.models.mcp_connect_generation import (
    AgentccMCPConnectGeneration,
    AgentccMCPSharedConnectGeneration,
)
from agentcc.models.mcp_credential import AgentccMCPCredential
from agentcc.models.mcp_upstream_oauth import (
    AgentccMCPPersonalKey,
    AgentccMCPUpstreamTokenAudit,
)
from agentcc.services import (
    gateway_client,
    key_rotation_mcp,
    mcp_oauth_cancellation,
    mcp_personal_keys,
    mcp_safe_fetch,
)
from agentcc.services import mcp_upstream_oauth as connect
from agentcc.services import microsoft_client_identity as ms_identity
from agentcc.services import microsoft_connect_gate as ms_gate
from agentcc.services.mcp_connect_clients import OrgClientRequired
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
from tfc.constants.levels import Level

pytestmark = pytest.mark.django_db

INTERNAL_TOKEN_URL = "/agentcc/internal/mcp/upstream-token/"
PERSONAL_KEY_URL = "/agentcc/mcp/keys/{}/personal/"


@pytest.fixture(autouse=True)
def _settings(settings, monkeypatch):
    settings.AGENTCC_MCP_CONNECT_CALLBACK_URL = CALLBACK
    settings.AGENTCC_MCP_CONNECT_CONSOLE_URL = CONSOLE
    # On by default only when self-hosted; while off, these servers answer 404.
    monkeypatch.setenv("AGENTCC_MCP_UPSTREAM_OAUTH_ENABLED", "true")
    monkeypatch.setenv(connect.INTERNAL_SECRET_ENV, INTERNAL_SECRET)
    monkeypatch.setattr(gateway_client, "AGENTCC_ADMIN_TOKEN", ADMIN_TOKEN)


@pytest.fixture
def vendor(monkeypatch):
    fake = FakeVendor()
    monkeypatch.setattr(mcp_safe_fetch, "fetch", fake.fetch)
    return fake


@pytest.fixture
def purges():
    calls = []
    with patch(
        "agentcc.services.gateway_admin.mcp_credentials.purge",
        side_effect=lambda *args, **kwargs: calls.append((args, kwargs)) or True,
    ):
        yield calls


def _make_key(org, user, suffix="1"):
    return AgentccAPIKey.no_workspace_objects.create(
        organization=org,
        user=user,
        name=f"key-{suffix}",
        gateway_key_id=f"gw-key-{suffix}",
        key_prefix="fagi_test",
    )


def _complete_user_connect(client, vendor, server_id=SERVER_ID):
    started = client.post(START.format(server_id), {}, format="json")
    assert started.status_code == 200, started.content
    url = started.json()["result"]["authorize_url"]
    (cookie_name,) = [c for c in started.cookies if c.startswith(connect.COOKIE_PREFIX)]
    browser = Client()
    browser.cookies[cookie_name] = started.cookies[cookie_name].value
    code, state = vendor.authorize(url)
    page = browser.get(CALLBACK_PATH, {"code": code, "state": state, "iss": ISSUER})
    assert page.status_code == 200, page.content


def _signed_in(user):
    """A client with a real sign-in, so the routes' own authentication runs."""
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {issue_tokens(user)['access']}")
    return client


def _own_account_replies(client):
    return [
        client.post(START.format(SERVER_ID), {}, format="json"),
        client.delete(f"/agentcc/mcp/connect/{SERVER_ID}/"),
    ]


def _per_user_server(organization):
    entry = {
        "url": SERVER_URL,
        "transport": "http",
        "credential": {"mode": "per_user"},
    }
    seed_config(organization, {SERVER_ID: entry})


def test_own_account_routes_follow_the_required_second_factor(
    organization, user, workspace, vendor, purges
):
    _per_user_server(organization)
    client = _signed_in(user)
    Organization.objects.filter(pk=organization.pk).update(
        require_2fa=True,
        require_2fa_grace_period_days=0,
        require_2fa_enforced_at=timezone.now() - timedelta(days=30),
    )
    for reply in _own_account_replies(client):
        assert reply.status_code == 403, reply.content
        assert "2fa_required" in reply.content.decode()

    # Within the grace period, and with a second factor, the routes answer.
    Organization.objects.filter(pk=organization.pk).update(
        require_2fa_grace_period_days=60
    )
    _complete_user_connect(client, vendor)
    Organization.objects.filter(pk=organization.pk).update(
        require_2fa_grace_period_days=0
    )
    UserTOTPDevice.objects.create(
        user=user, secret_encrypted="synthetic-secret", confirmed=True
    )
    assert [r.status_code for r in _own_account_replies(client)] == [200, 200]


@pytest.mark.usefixtures("waitlist_on")
def test_own_account_routes_follow_the_launch_waitlist(organization, user, workspace):
    client = _signed_in(user)
    for reply in _own_account_replies(client):
        assert reply.status_code != 403, reply.content
    Organization.objects.filter(pk=organization.pk).update(waitlist_gated=True)
    for reply in _own_account_replies(client):
        assert reply.status_code == 403, reply.content
        assert "waitlisted" in reply.content.decode()


def test_personal_key_toggle_enforces_owner_only_and_org_isolation(
    auth_client, organization, user, workspace
):
    own_key = _make_key(organization, user, suffix="own")
    teammate, teammate_client = member(organization, workspace, level=Level.ADMIN)
    other_org = Organization.objects.create(name="Other Personal Key Org")
    other_key = _make_key(other_org, user, suffix="other-org")

    enable = auth_client.post(
        PERSONAL_KEY_URL.format(own_key.pk), {"personal": True}, format="json"
    )
    assert enable.status_code == 200
    assert enable.json()["result"] == {"key_id": str(own_key.pk), "personal": True}
    assert mcp_personal_keys.is_personal(own_key) is True
    assert mcp_personal_keys.payload_metadata([own_key]) == {
        own_key.pk: {"mcp_personal": str(user.pk)}
    }

    # Even an org admin cannot toggle another member'''s key.
    forbidden = teammate_client.post(
        PERSONAL_KEY_URL.format(own_key.pk), {"personal": False}, format="json"
    )
    assert forbidden.status_code == 403
    assert mcp_personal_keys.is_personal(own_key) is True

    # Cross-org key answers 404 without leaking existence.
    cross_org = auth_client.post(
        PERSONAL_KEY_URL.format(other_key.pk), {"personal": True}, format="json"
    )
    assert cross_org.status_code == 404

    disable = auth_client.post(
        PERSONAL_KEY_URL.format(own_key.pk), {"personal": False}, format="json"
    )
    assert disable.status_code == 200
    assert disable.json()["result"]["personal"] is False
    assert not AgentccMCPPersonalKey.objects.filter(api_key=own_key).exists()
    assert mcp_personal_keys.payload_metadata([own_key]) == {}


def test_internal_upstream_token_auth_delivery_refresh_and_audit(
    auth_client, organization, user, vendor, purges, monkeypatch
):
    seed_config(
        organization,
        {
            SERVER_ID: {
                "url": SERVER_URL,
                "transport": "http",
                "credential": {"mode": "per_user"},
            }
        },
    )
    _complete_user_connect(auth_client, vendor)

    http = Client()
    payload = {
        "org_id": str(organization.pk),
        "user_id": str(user.pk),
        "server_id": SERVER_ID,
    }

    # Missing or wrong secret fails closed with 401 and no-store.
    no_secret = http.post(INTERNAL_TOKEN_URL, payload, content_type="application/json")
    assert no_secret.status_code == 401
    assert no_secret["Cache-Control"] == "no-store"

    # Admin token must never be accepted as internal secret.
    monkeypatch.setenv(connect.INTERNAL_SECRET_ENV, ADMIN_TOKEN)
    same_as_admin = http.post(
        INTERNAL_TOKEN_URL,
        payload,
        content_type="application/json",
        HTTP_X_AGENTCC_MCP_INTERNAL=ADMIN_TOKEN,
    )
    assert same_as_admin.status_code == 401
    monkeypatch.setenv(connect.INTERNAL_SECRET_ENV, INTERNAL_SECRET)

    # Valid secret delivers access token and logs audit row without token material.
    ok = http.post(
        INTERNAL_TOKEN_URL,
        payload,
        content_type="application/json",
        HTTP_X_AGENTCC_MCP_INTERNAL=INTERNAL_SECRET,
    )
    assert ok.status_code == 200
    assert ok["Cache-Control"] == "no-store"
    body = ok.json()
    assert body["token_type"] == "Bearer"
    assert body["access_token"]
    assert "refresh_token" not in body
    assert AgentccMCPUpstreamTokenAudit.objects.filter(
        org_id=str(organization.pk),
        user_id=str(user.pk),
        server_id=SERVER_ID,
        outcome="ok",
    ).exists()

    # Force expiry to verify automatic refresh rotation.
    row = AgentccMCPCredential.objects.get(
        organization=organization, user=user, server_id=SERVER_ID, scope="user"
    )
    old_secret = row.encrypted_secret
    row.token_expires_at = timezone.now() - timedelta(minutes=5)
    row.save(update_fields=["token_expires_at"])

    refreshed = http.post(
        INTERNAL_TOKEN_URL,
        payload,
        content_type="application/json",
        HTTP_X_AGENTCC_MCP_INTERNAL=INTERNAL_SECRET,
    )
    assert refreshed.status_code == 200
    assert refreshed.json()["access_token"] != body["access_token"]
    row.refresh_from_db()
    assert row.encrypted_secret != old_secret


def test_token_of_a_catalogue_app_is_delivered_when_the_switch_is_not_set(
    auth_client, organization, user, vendor, purges, monkeypatch
):
    entry = {
        "url": SERVER_URL,
        "transport": "http",
        "credential": {"mode": "per_user"},
        "catalog_ref": "cal/mcp@1.0.0",
    }
    seed_config(organization, {SERVER_ID: entry})
    monkeypatch.delenv("AGENTCC_MCP_CATALOG_ENABLED", raising=False)
    # Connect with the switch on: only the delivery is under test.
    with override_settings(AGENTCC_MCP_CATALOG_ENABLED=True):
        _complete_user_connect(auth_client, vendor)

    response = Client().post(
        INTERNAL_TOKEN_URL,
        {
            "org_id": str(organization.pk),
            "user_id": str(user.pk),
            "server_id": SERVER_ID,
        },
        content_type="application/json",
        HTTP_X_AGENTCC_MCP_INTERNAL=INTERNAL_SECRET,
    )

    assert response.status_code == 200, response.content
    assert response.json()["access_token"]


def test_shared_oauth_requires_admin_and_delivers_shared_token(
    auth_client, organization, user, workspace, vendor, purges, monkeypatch
):
    from agentcc.services import config_push

    monkeypatch.setattr(config_push, "push_org_config", lambda *args, **kwargs: True)
    seed_config(
        organization,
        {
            SERVER_ID: {
                "url": SERVER_URL,
                "transport": "http",
                "credential": {"mode": "shared", "kind": "oauth"},
            }
        },
    )
    _, member_client = member(organization, workspace, level=Level.MEMBER)
    admin_user, admin_client = member(organization, workspace, level=Level.ADMIN)

    # Non-admin member cannot start a shared OAuth connect.
    refused = member_client.post(
        START.format(SERVER_ID), {"mode": "shared"}, format="json"
    )
    assert refused.status_code == 403

    # Admin starts and completes shared OAuth connect.
    started = admin_client.post(
        START.format(SERVER_ID), {"mode": "shared"}, format="json"
    )
    assert started.status_code == 200, started.content
    url = started.json()["result"]["authorize_url"]
    (cookie_name,) = [c for c in started.cookies if c.startswith(connect.COOKIE_PREFIX)]
    browser = Client()
    browser.cookies[cookie_name] = started.cookies[cookie_name].value
    code, state = vendor.authorize(url)
    page = browser.get(CALLBACK_PATH, {"code": code, "state": state, "iss": ISSUER})
    assert page.status_code == 200, page.content

    http = Client()
    token_resp = http.post(
        INTERNAL_TOKEN_URL,
        {"org_id": str(organization.pk), "server_id": SERVER_ID, "scope": "shared"},
        content_type="application/json",
        HTTP_X_AGENTCC_MCP_INTERNAL=INTERNAL_SECRET,
    )
    assert token_resp.status_code == 200
    assert token_resp.json()["access_token"]

    # Admin disconnects shared account and bumps shared generation fence.
    disc = admin_client.delete(f"/agentcc/mcp/connect/{SERVER_ID}/?mode=shared")
    assert disc.status_code == 200
    assert AgentccMCPSharedConnectGeneration.objects.filter(
        organization=organization, server_id=SERVER_ID, generation__gte=1
    ).exists()


def test_oauth_cancellation_fences_in_flight_start(
    auth_client, organization, user, vendor, purges
):
    seed_config(
        organization,
        {
            SERVER_ID: {
                "url": SERVER_URL,
                "transport": "http",
                "credential": {"mode": "per_user"},
            }
        },
    )
    started = auth_client.post(START.format(SERVER_ID), {}, format="json")
    assert started.status_code == 200
    url = started.json()["result"]["authorize_url"]
    (cookie_name,) = [c for c in started.cookies if c.startswith(connect.COOKIE_PREFIX)]

    # Disconnect while OAuth browser sign-in is still in flight: returns 404
    # (no active credential yet) while bumping the cancellation generation.
    disc = auth_client.delete(f"/agentcc/mcp/connect/{SERVER_ID}/")
    assert disc.status_code == 404
    assert AgentccMCPConnectGeneration.objects.filter(
        organization=organization, user=user, server_id=SERVER_ID, generation=1
    ).exists()

    browser = Client()
    browser.cookies[cookie_name] = started.cookies[cookie_name].value
    code, state = vendor.authorize(url)
    page = browser.get(CALLBACK_PATH, {"code": code, "state": state, "iss": ISSUER})
    assert page.status_code == 400
    assert not AgentccMCPCredential.objects.filter(
        organization=organization, user=user, server_id=SERVER_ID, status="active"
    ).exists()
    assert mcp_oauth_cancellation.current(organization.pk, user.pk, SERVER_ID) == 1


def test_key_rotation_mcp_and_key_permissions_and_microsoft_gate(
    organization, monkeypatch
):
    mcp = {
        "virtual_servers": {
            "vs1": {
                "access": {
                    "keys": ["old-key", "keep-key"],
                    "rules": [
                        {"match": {"key_ids": ["old-key"], "keyIds": ["old-key"]}}
                    ],
                }
            }
        }
    }
    migrated = key_rotation_mcp.replace_mcp_key(mcp, "old-key", "new-key")
    assert migrated["virtual_servers"]["vs1"]["access"]["keys"] == [
        "new-key",
        "keep-key",
    ]
    assert migrated["virtual_servers"]["vs1"]["access"]["rules"][0]["match"] == {
        "key_ids": ["new-key"],
        "keyIds": ["new-key"],
    }

    with pytest.raises(key_rotation_mcp.KeyTransactionUnavailable):
        key_rotation_mcp.lock_rotation_config(organization, using="non_default")

    class _FakeReq:
        def __init__(self, org, headers):
            self.organization = org
            self.workspace = None
            self.headers = headers
            self.query_params = {}

    assert (
        explicit_scope_matches(
            _FakeReq(organization, {"X-Organization-Id": str(organization.pk)})
        )
        is True
    )
    assert (
        explicit_scope_matches(
            _FakeReq(organization, {"X-Organization-Id": "not-a-uuid"})
        )
        is False
    )

    # Microsoft gate stays fail-closed by default (MICROSOFT_CONNECT_ENABLED off),
    # allows platform clients once opted in (MICROSOFT_PLATFORM_CLIENT_LIFTED=True),
    # and still denies unproven grants when platform lift is explicitly disabled.
    ms_entry = {
        "url": "https://graph.microsoft.com/mcp",
        "credential": {"mode": "per_user"},
    }
    monkeypatch.delenv(ms_gate.MICROSOFT_CONNECT_ENABLED, raising=False)
    assert ms_gate.blocked(ms_entry, server_id="custom") is True
    assert ms_gate.platform_allowed(ms_entry, server_id="custom") is True
    monkeypatch.setattr(ms_gate, "MICROSOFT_PLATFORM_CLIENT_LIFTED", False)
    with pytest.raises(OrgClientRequired):
        ms_identity.deny_if_excluded("", origins=("https://login.microsoftonline.com",))
