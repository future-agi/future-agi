"""Tests for GET /agentcc/internal/mcp/connector-triggers/poll-targets/."""

from __future__ import annotations

import json
from datetime import timedelta

import pytest
from django.test import Client
from django.utils import timezone

from accounts.models import Organization
from accounts.models.workspace import Workspace
from agentcc.models.hosted_connect import AgentccEndUser
from agentcc.models.mcp_credential import AgentccMCPCredential
from agentcc.models.org_config import AgentccOrgConfig
from agentcc.services import gateway_client, mcp_upstream_tokens
from agentcc.services import mcp_upstream_oauth as connect
from agentcc.services.credential_manager import encrypt_token
from agentcc.services.mcp_credentials import origin_of
from agentcc.tests.mcp_upstream_oauth_helpers import (
    ADMIN_TOKEN,
    CALLBACK,
    CONSOLE,
    INTERNAL_SECRET,
    member,
)

pytestmark = pytest.mark.django_db

POLL_TARGETS_URL = "/agentcc/internal/mcp/connector-triggers/poll-targets/"
INTERNAL_TOKEN_URL = "/agentcc/internal/mcp/upstream-token/"
GMAIL_URL = "https://gmail.googleapis.com/mcp"
GMAIL_ORIGIN = origin_of(GMAIL_URL)
GMAIL_CATALOG_REF = "gmail/futureagi-rest@2.0.0"
GITHUB_URL = "https://api.githubcopilot.com/mcp/"
GITHUB_ORIGIN = origin_of(GITHUB_URL)


@pytest.fixture(autouse=True)
def _settings(settings, monkeypatch):
    settings.AGENTCC_MCP_CONNECT_CALLBACK_URL = CALLBACK
    settings.AGENTCC_MCP_CONNECT_CONSOLE_URL = CONSOLE
    settings.AGENTCC_MCP_CATALOG_ENABLED = True
    monkeypatch.setenv("AGENTCC_MCP_UPSTREAM_OAUTH_ENABLED", "true")
    monkeypatch.setenv("AGENTCC_MCP_K2_APPS_ENABLED", "true")
    monkeypatch.setenv(connect.INTERNAL_SECRET_ENV, INTERNAL_SECRET)
    monkeypatch.setattr(gateway_client, "AGENTCC_ADMIN_TOKEN", ADMIN_TOKEN)


def _make_org_config(org, servers, *, enabled=True, is_active=True, deleted=False):
    return AgentccOrgConfig.no_workspace_objects.create(
        organization=org,
        version=1,
        mcp={"enabled": enabled, "servers": servers},
        is_active=is_active,
        deleted=deleted,
    )


def _make_oauth_credential(
    *,
    org,
    server_id="gmail",
    scope=AgentccMCPCredential.Scope.SHARED,
    user=None,
    end_user=None,
    origin=GMAIL_ORIGIN,
    status=AgentccMCPCredential.Status.ACTIVE,
    version=1,
    purge_pending=False,
    access_token="synthetic-gmail-access-token-secret",
    refresh_token="synthetic-gmail-refresh-token-secret",
):
    return AgentccMCPCredential.objects.create(
        organization=org,
        server_id=server_id,
        scope=scope,
        user=user,
        end_user=end_user,
        kind=AgentccMCPCredential.Kind.OAUTH,
        origin=origin,
        encrypted_secret=encrypt_token(access_token),
        encrypted_refresh=encrypt_token(refresh_token),
        token_expires_at=timezone.now() + timedelta(hours=1),
        oauth_issuer="https://accounts.google.com",
        oauth_client_id="google-client-id",
        status=status,
        version=version,
        gateway_purge_pending=purge_pending,
    )


def test_poll_targets_auth_boundaries_and_headers():
    client = Client()

    # Missing header -> 401 with Cache-Control: no-store
    resp = client.get(POLL_TARGETS_URL)
    assert resp.status_code == 401
    assert resp["Cache-Control"] == "no-store"
    assert resp["Pragma"] == "no-cache"

    # Wrong secret -> 401
    resp = client.get(POLL_TARGETS_URL, HTTP_X_AGENTCC_MCP_INTERNAL="wrong-secret")
    assert resp.status_code == 401

    # Admin token must NEVER be accepted as internal secret -> 401
    resp = client.get(POLL_TARGETS_URL, HTTP_X_AGENTCC_MCP_INTERNAL=ADMIN_TOKEN)
    assert resp.status_code == 401

    # POST is rejected -> 405
    resp = client.post(POLL_TARGETS_URL, HTTP_X_AGENTCC_MCP_INTERNAL=INTERNAL_SECRET)
    assert resp.status_code == 405

    # Valid secret -> 200 with empty list when no connectors configured
    resp = client.get(POLL_TARGETS_URL, HTTP_X_AGENTCC_MCP_INTERNAL=INTERNAL_SECRET)
    assert resp.status_code == 200
    assert resp["Cache-Control"] == "no-store"
    assert resp["Pragma"] == "no-cache"
    assert resp.json() == {"targets": []}


def test_poll_targets_shared_oauth_gmail_and_token_roundtrip():
    org = Organization.objects.create(name="Gmail Shared Org")
    raw_token = "synthetic-shared-gmail-bearer-token-98765"
    raw_refresh = "synthetic-shared-gmail-refresh-token-54321"
    cred = _make_oauth_credential(
        org=org,
        server_id="gmail",
        scope=AgentccMCPCredential.Scope.SHARED,
        version=3,
        access_token=raw_token,
        refresh_token=raw_refresh,
    )
    _make_org_config(
        org,
        {
            "gmail": {
                "url": GMAIL_URL,
                "catalog_ref": GMAIL_CATALOG_REF,
                "credential": {
                    "mode": "shared",
                    "kind": "oauth",
                    "credential_id": str(cred.pk),
                    "state": "active",
                },
                "triggers": {
                    "poll_interval_seconds": 45,
                    "label_id": "INBOX",
                },
            }
        },
    )

    client = Client()
    resp = client.get(POLL_TARGETS_URL, HTTP_X_AGENTCC_MCP_INTERNAL=INTERNAL_SECRET)
    assert resp.status_code == 200
    raw_body = resp.content.decode("utf-8")
    assert raw_token not in raw_body
    assert raw_refresh not in raw_body
    assert cred.encrypted_secret not in raw_body

    payload = resp.json()
    assert len(payload["targets"]) == 1
    target = payload["targets"][0]
    assert target == {
        "org_id": str(org.pk),
        "account": str(cred.pk),
        "connector_id": "gmail",
        "provider_id": "gmail",
        "endpoint_id": f"poll-gmail-{cred.pk}",
        "key_epoch": f"cred-{cred.pk}",
        "event": "new_email",
        "delivery": "poll",
        "cursor_key": f"poll-gmail-{cred.pk}",
        "poll_interval_seconds": 45,
        "metadata": {
            "server_id": "gmail",
            "scope": "shared",
            "labelId": "INBOX",
        },
    }

    # Verify target metadata directly resolves a live token via upstream-token endpoint.
    tok_resp = client.post(
        INTERNAL_TOKEN_URL,
        data=json.dumps(
            {
                "org_id": target["org_id"],
                "server_id": target["metadata"]["server_id"],
                "scope": target["metadata"]["scope"],
            }
        ),
        content_type="application/json",
        HTTP_X_AGENTCC_MCP_INTERNAL=INTERNAL_SECRET,
    )
    assert tok_resp.status_code == 200
    tok_data = tok_resp.json()
    assert tok_data["access_token"] == raw_token
    assert tok_data["token_type"] == "Bearer"


def test_poll_targets_per_user_and_end_user_and_tenancy_exclusions():
    org_a = Organization.objects.create(name="Org A")
    ws_a = Workspace.objects.create(organization=org_a, name="WS A")
    org_b = Organization.objects.create(name="Org B")
    ws_b = Workspace.objects.create(organization=org_b, name="WS B")

    active_member, _ = member(org_a, ws_a)
    origin_mismatch_member, _ = member(org_a, ws_a)
    purge_pending_member, _ = member(org_a, ws_a)
    outsider, _ = member(org_b, ws_b)

    end_user_a = AgentccEndUser.objects.create(
        organization=org_a, external_user_id="customer-a-1"
    )
    end_user_b = AgentccEndUser.objects.create(
        organization=org_b, external_user_id="customer-b-1"
    )

    # Org A: per-user Gmail server with valid member, outsider user, valid end-user,
    # cross-org end-user, revoked cred, origin-mismatched cred, purge-pending cred.
    cred_member = _make_oauth_credential(
        org=org_a,
        server_id="gmail-personal",
        scope=AgentccMCPCredential.Scope.USER,
        user=active_member,
        version=2,
    )
    _make_oauth_credential(
        org=org_a,
        server_id="gmail-personal",
        scope=AgentccMCPCredential.Scope.USER,
        user=outsider,  # Not a member of org_a -> must be excluded
    )
    cred_end_user = _make_oauth_credential(
        org=org_a,
        server_id="gmail-personal",
        scope=AgentccMCPCredential.Scope.END_USER,
        end_user=end_user_a,
        version=4,
    )
    _make_oauth_credential(
        org=org_a,
        server_id="gmail-personal",
        scope=AgentccMCPCredential.Scope.END_USER,
        end_user=end_user_b,  # End user belongs to org_b -> must be excluded
    )
    _make_oauth_credential(
        org=org_a,
        server_id="gmail-personal",
        scope=AgentccMCPCredential.Scope.USER,
        user=active_member,
        status=AgentccMCPCredential.Status.REVOKED,
    )
    _make_oauth_credential(
        org=org_a,
        server_id="gmail-personal",
        scope=AgentccMCPCredential.Scope.USER,
        user=origin_mismatch_member,
        origin="https://evil.example.com",
    )
    _make_oauth_credential(
        org=org_a,
        server_id="gmail-personal",
        scope=AgentccMCPCredential.Scope.USER,
        user=purge_pending_member,
        purge_pending=True,
    )

    # Non-Gmail connector (GitHub) must never be returned as a Gmail poll target.
    cred_gh = _make_oauth_credential(
        org=org_a,
        server_id="github",
        scope=AgentccMCPCredential.Scope.SHARED,
        origin=GITHUB_ORIGIN,
    )

    _make_org_config(
        org_a,
        {
            "gmail-personal": {
                "url": GMAIL_URL,
                "catalog_ref": GMAIL_CATALOG_REF,
                "credential": {"mode": "per_user"},
                "triggers": {"poll_interval_seconds": 1},  # Clamped up to 10s
            },
            "github": {
                "url": GITHUB_URL,
                "catalog_ref": "github/official@1.0.0",
                "credential": {
                    "mode": "shared",
                    "kind": "oauth",
                    "credential_id": str(cred_gh.pk),
                    "state": "active",
                },
            },
        },
    )

    # Org B: MCP disabled -> must produce zero targets even with an active credential.
    cred_b = _make_oauth_credential(
        org=org_b,
        server_id="gmail",
        scope=AgentccMCPCredential.Scope.SHARED,
    )
    _make_org_config(
        org_b,
        {
            "gmail": {
                "url": GMAIL_URL,
                "catalog_ref": GMAIL_CATALOG_REF,
                "credential": {
                    "mode": "shared",
                    "kind": "oauth",
                    "credential_id": str(cred_b.pk),
                    "state": "active",
                },
            }
        },
        enabled=False,
    )

    client = Client()
    resp = client.get(POLL_TARGETS_URL, HTTP_X_AGENTCC_MCP_INTERNAL=INTERNAL_SECRET)
    assert resp.status_code == 200
    targets = resp.json()["targets"]
    assert len(targets) == 2

    by_account = {t["account"]: t for t in targets}
    expected_member_account = f"user:{active_member.pk}"
    expected_end_user_account = "user:customer-a-1"
    assert set(by_account.keys()) == {
        expected_member_account,
        expected_end_user_account,
    }

    member_target = by_account[expected_member_account]
    assert member_target["org_id"] == str(org_a.pk)
    assert member_target["endpoint_id"] == f"poll-gmail-user:{active_member.pk}"
    assert member_target["key_epoch"] == f"user-{active_member.pk}"
    assert member_target["cursor_key"] == f"poll-gmail-{cred_member.pk}"
    assert member_target["poll_interval_seconds"] == 10
    assert member_target["metadata"] == {
        "server_id": "gmail-personal",
        "scope": "user",
        "user_id": str(active_member.pk),
    }

    end_user_target = by_account[expected_end_user_account]
    assert end_user_target["org_id"] == str(org_a.pk)
    assert end_user_target["endpoint_id"] == "poll-gmail-user:customer-a-1"
    assert end_user_target["key_epoch"] == "user-customer-a-1"
    assert end_user_target["cursor_key"] == f"poll-gmail-{cred_end_user.pk}"
    assert end_user_target["metadata"] == {
        "server_id": "gmail-personal",
        "scope": "end_user",
        "end_user": "customer-a-1",
    }


def test_poll_targets_respects_k2_and_catalog_feature_gates(monkeypatch):
    org = Organization.objects.create(name="Feature Gate Org")
    cred = _make_oauth_credential(
        org=org,
        server_id="gmail",
        scope=AgentccMCPCredential.Scope.SHARED,
    )
    _make_org_config(
        org,
        {
            "gmail": {
                "url": GMAIL_URL,
                "catalog_ref": GMAIL_CATALOG_REF,
                "credential": {
                    "mode": "shared",
                    "kind": "oauth",
                    "credential_id": str(cred.pk),
                    "state": "active",
                },
            }
        },
    )

    client = Client()
    # With K2 disabled, Gmail is hidden and must not be returned.
    monkeypatch.setenv("AGENTCC_MCP_K2_APPS_ENABLED", "false")
    resp = client.get(POLL_TARGETS_URL, HTTP_X_AGENTCC_MCP_INTERNAL=INTERNAL_SECRET)
    assert resp.status_code == 200
    assert resp.json() == {"targets": []}


def test_poll_targets_key_epoch_stable_across_oauth_refresh_and_changes_on_reconnect(
    monkeypatch,
):
    org = Organization.objects.create(name="Gmail Refresh Epoch Org")
    ws = Workspace.objects.create(organization=org, name="Refresh WS")
    active_member, _ = member(org, ws)

    shared_cred = _make_oauth_credential(
        org=org,
        server_id="gmail",
        scope=AgentccMCPCredential.Scope.SHARED,
        version=1,
        access_token="synthetic-shared-access-before-refresh",
        refresh_token="synthetic-shared-refresh-token",
    )
    shared_cred.token_expires_at = timezone.now() + timedelta(seconds=30)
    shared_cred.save(update_fields=["token_expires_at"])

    user_cred = _make_oauth_credential(
        org=org,
        server_id="gmail-personal",
        scope=AgentccMCPCredential.Scope.USER,
        user=active_member,
        version=1,
        access_token="synthetic-user-access-before-refresh",
        refresh_token="synthetic-user-refresh-token",
    )
    user_cred.token_expires_at = timezone.now() + timedelta(seconds=30)
    user_cred.save(update_fields=["token_expires_at"])

    cfg = _make_org_config(
        org,
        {
            "gmail": {
                "url": GMAIL_URL,
                "catalog_ref": GMAIL_CATALOG_REF,
                "credential": {
                    "mode": "shared",
                    "kind": "oauth",
                    "credential_id": str(shared_cred.pk),
                    "state": "active",
                },
            },
            "gmail-personal": {
                "url": GMAIL_URL,
                "catalog_ref": GMAIL_CATALOG_REF,
                "credential": {"mode": "per_user"},
            },
        },
    )

    client = Client()
    before_resp = client.get(
        POLL_TARGETS_URL, HTTP_X_AGENTCC_MCP_INTERNAL=INTERNAL_SECRET
    )
    assert before_resp.status_code == 200
    before_by_server = {t["connector_id"]: t for t in before_resp.json()["targets"]}
    assert set(before_by_server.keys()) == {"gmail", "gmail-personal"}
    shared_before = before_by_server["gmail"]
    user_before = before_by_server["gmail-personal"]
    assert shared_before["key_epoch"] == f"cred-{shared_cred.pk}"
    assert user_before["account"] == f"user:{active_member.pk}"
    assert user_before["endpoint_id"] == f"poll-gmail-user:{active_member.pk}"
    assert user_before["key_epoch"] == f"user-{active_member.pk}"
    assert user_before["cursor_key"] == f"poll-gmail-{user_cred.pk}"

    # Simulate OAuth access-token refresh via mcp_upstream_tokens._refreshed
    # (bumping credential.version and rotated_at on both shared and user rows).
    def fake_refresh(row, _url):
        return mcp_upstream_tokens.RefreshResult(
            tokens=connect._Tokens(
                access=connect.Sealed(f"synthetic-refreshed-access-{row.server_id}"),
                refresh=connect.Sealed(f"synthetic-refreshed-refresh-{row.server_id}"),
                expires_at=timezone.now() + timedelta(hours=1),
                scopes=("https://www.googleapis.com/auth/gmail.readonly",),
            )
        )

    monkeypatch.setattr(mcp_upstream_tokens, "_refresh", fake_refresh)
    monkeypatch.setattr(mcp_upstream_tokens, "evict_user", lambda _row: True)

    shared_answer = mcp_upstream_tokens.shared_token(str(org.pk), "gmail")
    assert shared_answer.outcome == "refreshed"
    shared_cred.refresh_from_db()
    assert shared_cred.version == 2

    user_answer = mcp_upstream_tokens.upstream_token(
        str(org.pk), str(active_member.pk), "gmail-personal"
    )
    assert user_answer.outcome == "refreshed"
    user_cred.refresh_from_db()
    assert user_cred.version == 2

    after_refresh_resp = client.get(
        POLL_TARGETS_URL, HTTP_X_AGENTCC_MCP_INTERNAL=INTERNAL_SECRET
    )
    assert after_refresh_resp.status_code == 200
    after_by_server = {
        t["connector_id"]: t for t in after_refresh_resp.json()["targets"]
    }
    assert after_by_server["gmail"] == shared_before
    assert after_by_server["gmail"]["key_epoch"] == f"cred-{shared_cred.pk}"
    assert after_by_server["gmail-personal"] == user_before
    assert after_by_server["gmail-personal"]["key_epoch"] == f"user-{active_member.pk}"

    # Revoking the shared credential drops it from the poll-targets feed.
    shared_cred.status = AgentccMCPCredential.Status.REVOKED
    shared_cred.save(update_fields=["status"])
    revoked_resp = client.get(
        POLL_TARGETS_URL, HTTP_X_AGENTCC_MCP_INTERNAL=INTERNAL_SECRET
    )
    assert revoked_resp.status_code == 200
    revoked_servers = {t["connector_id"] for t in revoked_resp.json()["targets"]}
    assert "gmail" not in revoked_servers
    assert "gmail-personal" in revoked_servers

    # Reconnecting after revocation creates a new credential row with a new key_epoch.
    reconnected_cred = _make_oauth_credential(
        org=org,
        server_id="gmail",
        scope=AgentccMCPCredential.Scope.SHARED,
        version=1,
        access_token="synthetic-reconnected-access",
        refresh_token="synthetic-reconnected-refresh",
    )
    cfg.mcp["servers"]["gmail"]["credential"]["credential_id"] = str(
        reconnected_cred.pk
    )
    cfg.save(update_fields=["mcp"])

    reconnected_resp = client.get(
        POLL_TARGETS_URL, HTTP_X_AGENTCC_MCP_INTERNAL=INTERNAL_SECRET
    )
    assert reconnected_resp.status_code == 200
    reconnected_by_server = {
        t["connector_id"]: t for t in reconnected_resp.json()["targets"]
    }
    assert reconnected_by_server["gmail"]["key_epoch"] == f"cred-{reconnected_cred.pk}"
    assert reconnected_by_server["gmail"]["key_epoch"] != shared_before["key_epoch"]


def test_poll_targets_per_user_revision_matches_gateway_key_epoch():
    org = Organization.objects.create(name="Gmail Revision Org")
    ws = Workspace.objects.create(organization=org, name="Rev WS")
    active_member, _ = member(org, ws)

    cred = _make_oauth_credential(
        org=org,
        server_id="gmail-personal",
        scope=AgentccMCPCredential.Scope.USER,
        user=active_member,
    )
    _make_org_config(
        org,
        {
            "gmail-personal": {
                "url": GMAIL_URL,
                "catalog_ref": GMAIL_CATALOG_REF,
                "credential": {"mode": "per_user", "revision": 3},
            }
        },
    )

    client = Client()
    resp = client.get(POLL_TARGETS_URL, HTTP_X_AGENTCC_MCP_INTERNAL=INTERNAL_SECRET)
    assert resp.status_code == 200
    targets = resp.json()["targets"]
    assert len(targets) == 1
    assert targets[0]["account"] == f"user:{active_member.pk}"
    assert targets[0]["endpoint_id"] == f"poll-gmail-user:{active_member.pk}"
    assert targets[0]["key_epoch"] == f"user-{active_member.pk}-r3"
    assert targets[0]["cursor_key"] == f"poll-gmail-{cred.pk}"


def test_poll_targets_drops_colliding_member_and_end_user_endpoint_identities(caplog):
    """Fail closed when a member user_id collides with an end_user external_user_id."""
    org = Organization.objects.create(name="Gmail Collision Org")
    ws = Workspace.objects.create(organization=org, name="Collision WS")
    colliding_member, _ = member(org, ws)
    safe_member, _ = member(org, ws)

    colliding_end_user = AgentccEndUser.objects.create(
        organization=org, external_user_id=str(colliding_member.pk)
    )
    safe_end_user = AgentccEndUser.objects.create(
        organization=org, external_user_id="customer-safe-1"
    )

    member_collision_cred = _make_oauth_credential(
        org=org,
        server_id="gmail-personal",
        scope=AgentccMCPCredential.Scope.USER,
        user=colliding_member,
        access_token="secret-member-collision-token",
    )
    end_user_collision_cred = _make_oauth_credential(
        org=org,
        server_id="gmail-personal",
        scope=AgentccMCPCredential.Scope.END_USER,
        end_user=colliding_end_user,
        access_token="secret-end-user-collision-token",
    )
    safe_member_cred = _make_oauth_credential(
        org=org,
        server_id="gmail-personal",
        scope=AgentccMCPCredential.Scope.USER,
        user=safe_member,
    )
    safe_end_user_cred = _make_oauth_credential(
        org=org,
        server_id="gmail-personal",
        scope=AgentccMCPCredential.Scope.END_USER,
        end_user=safe_end_user,
    )
    _make_org_config(
        org,
        {
            "gmail-personal": {
                "url": GMAIL_URL,
                "catalog_ref": GMAIL_CATALOG_REF,
                "credential": {"mode": "per_user"},
            }
        },
    )

    client = Client()
    with caplog.at_level("WARNING", logger="agentcc.services.mcp_poll_targets"):
        resp = client.get(POLL_TARGETS_URL, HTTP_X_AGENTCC_MCP_INTERNAL=INTERNAL_SECRET)
    assert resp.status_code == 200
    targets = resp.json()["targets"]

    colliding_endpoint = f"poll-gmail-user:{colliding_member.pk}"
    returned_endpoints = {t["endpoint_id"] for t in targets}
    returned_cursors = {t["cursor_key"] for t in targets}

    # Fail closed: neither the member nor the colliding end user is emitted.
    assert colliding_endpoint not in returned_endpoints
    assert f"poll-gmail-{member_collision_cred.pk}" not in returned_cursors
    assert f"poll-gmail-{end_user_collision_cred.pk}" not in returned_cursors

    # Non-colliding principals on the same server remain unaffected.
    assert returned_endpoints == {
        f"poll-gmail-user:{safe_member.pk}",
        "poll-gmail-user:customer-safe-1",
    }
    assert returned_cursors == {
        f"poll-gmail-{safe_member_cred.pk}",
        f"poll-gmail-{safe_end_user_cred.pk}",
    }

    # Warning log records IDs only, never secret tokens.
    warning_messages = [rec.getMessage() for rec in caplog.records]
    assert any(
        "mcp_poll_target_endpoint_collision_dropped" in msg
        and str(org.pk) in msg
        and "gmail-personal" in msg
        and colliding_endpoint in msg
        and str(member_collision_cred.pk) in msg
        and str(end_user_collision_cred.pk) in msg
        for msg in warning_messages
    ), f"missing collision warning in {warning_messages}"
    assert not any(
        "secret-member-collision-token" in msg
        or "secret-end-user-collision-token" in msg
        for msg in warning_messages
    )
