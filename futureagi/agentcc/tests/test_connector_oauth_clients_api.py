"""Integration and service tests for org-managed connector OAuth clients."""

from __future__ import annotations

import json
import uuid

import pytest
from rest_framework.request import Request
from rest_framework.test import APIRequestFactory

from accounts.models import Organization, User
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.workspace import Workspace, WorkspaceMembership
from agentcc.models import AgentccMCPCredential, AgentccOrgConfig
from agentcc.services import connector_oauth_clients as oauth_clients
from agentcc.services import mcp_credentials as vault
from agentcc.services.credential_manager import ENCRYPTED_PREFIX, decrypt_token
from agentcc.views.connector_oauth_clients import OAuthClientListView
from conftest import WorkspaceAwareAPIClient
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles

pytestmark = [pytest.mark.integration, pytest.mark.api, pytest.mark.django_db]

OAUTH_CLIENTS_URL = "/agentcc/connectors/oauth-clients/"


def _make_org_and_client(role: str = OrganizationRoles.ADMIN, level: int = Level.ADMIN):
    org = Organization.objects.create(name=f"OAuthOrg-{uuid.uuid4().hex[:8]}")
    ws = Workspace.objects.create(
        name=f"OAuthWS-{uuid.uuid4().hex[:8]}", organization=org
    )
    user = User.objects.create_user(
        email=f"oauth-{uuid.uuid4().hex[:8]}@futureagi.com",
        name="OAuth User",
        organization=org,
        organization_role=role,
    )
    membership = OrganizationMembership.no_workspace_objects.create(
        user=user,
        organization=org,
        role=role,
        level=level,
        is_active=True,
    )
    WorkspaceMembership.no_workspace_objects.create(
        user=user,
        workspace=ws,
        role=OrganizationRoles.WORKSPACE_MEMBER,
        level=Level.WORKSPACE_MEMBER,
        organization_membership=membership,
        is_active=True,
    )
    client = WorkspaceAwareAPIClient()
    client.force_authenticate(user=user)
    client.set_workspace(ws)
    return org, ws, user, client


def _seed_mcp_server(org: Organization, server_id: str, url: str) -> AgentccOrgConfig:
    cfg = AgentccOrgConfig(
        organization=org,
        version=1,
        is_active=True,
        mcp={
            "enabled": True,
            "servers": {
                server_id: {
                    "url": url,
                    "transport": "streamable_http",
                }
            },
        },
    )
    cfg.disable_auto_workspace_assignment = True  # type: ignore[attr-defined]  # test fixture bypasses workspace middleware
    cfg.save()
    return cfg


def test_create_list_detail_rotate_and_revoke_group_oauth_client_with_fernet_at_rest():
    org, _, _, client = _make_org_and_client()
    secret_v1 = "super-secret-oauth-client-v1"
    secret_v2 = "super-secret-oauth-client-v2"

    created = client.post(
        OAUTH_CLIENTS_URL,
        {
            "client_group": "github",
            "client_id": "gh-org-client-123",
            "client_secret": secret_v1,
            "label": "GitHub Enterprise App",
        },
        format="json",
    )
    assert created.status_code == 201
    assert created["Cache-Control"] == "no-store"
    body = created.json()
    assert body["status"] is True
    rec = body["result"]
    assert rec["client_group"] == "github"
    assert rec["server_id"] is None
    assert rec["client_id"] == "gh-org-client-123"
    assert rec["status"] == "active"
    assert rec["version"] == 1
    assert rec["has_secret"] is True
    assert secret_v1 not in created.content.decode("utf-8")

    row = AgentccMCPCredential.objects.get(pk=rec["id"])
    assert row.organization_id == org.pk
    assert row.server_id == "group:github"
    assert row.kind == AgentccMCPCredential.Kind.OAUTH_CLIENT
    assert row.encrypted_secret.startswith(ENCRYPTED_PREFIX)
    assert secret_v1 not in row.encrypted_secret
    assert decrypt_token(row.encrypted_secret) == secret_v1

    # Duplicate active client for same group returns 409
    dup = client.post(
        OAUTH_CLIENTS_URL,
        {
            "client_group": "github",
            "client_id": "gh-org-client-999",
            "client_secret": secret_v1,
        },
        format="json",
    )
    assert dup.status_code == 409

    # List & detail never echo secret
    listed = client.get(OAUTH_CLIENTS_URL)
    assert listed.status_code == 200
    assert listed["Cache-Control"] == "no-store"
    list_data = listed.json()
    assert list_data["count"] == 1
    assert list_data["results"][0]["id"] == rec["id"]
    assert secret_v1 not in listed.content.decode("utf-8")

    detail = client.get(f"{OAUTH_CLIENTS_URL}{rec['id']}/")
    assert detail.status_code == 200
    assert detail.json()["result"]["client_id"] == "gh-org-client-123"
    assert secret_v1 not in detail.content.decode("utf-8")

    # Rotate increments version and re-encrypts
    rotated = client.post(
        f"{OAUTH_CLIENTS_URL}{rec['id']}/rotate/",
        {"client_secret": secret_v2},
        format="json",
    )
    assert rotated.status_code == 200
    rot_rec = rotated.json()["result"]
    assert rot_rec["version"] == 2
    assert rot_rec["rotated_at"] is not None
    assert secret_v2 not in rotated.content.decode("utf-8")
    row.refresh_from_db()
    assert decrypt_token(row.encrypted_secret) == secret_v2

    # Revoke transitions to revoked and blocks further rotation
    revoked = client.delete(f"{OAUTH_CLIENTS_URL}{rec['id']}/")
    assert revoked.status_code == 200
    assert revoked.json()["result"]["status"] == "revoked"

    rotate_after_revoke = client.post(
        f"{OAUTH_CLIENTS_URL}{rec['id']}/rotate/",
        {"client_secret": "another-secret"},
        format="json",
    )
    assert rotate_after_revoke.status_code == 400


def test_cross_org_isolation_and_non_admin_forbidden():
    org_a, _, _, admin_a = _make_org_and_client(OrganizationRoles.ADMIN, Level.ADMIN)
    org_b, _, _, admin_b = _make_org_and_client(OrganizationRoles.ADMIN, Level.ADMIN)
    member_user = User.objects.create_user(
        email=f"member-{uuid.uuid4().hex[:8]}@futureagi.com",
        name="Member User",
        organization=org_a,
        organization_role=OrganizationRoles.WORKSPACE_MEMBER,
    )
    ws_a = Workspace.objects.filter(organization=org_a).first()
    assert ws_a is not None
    mem = OrganizationMembership.no_workspace_objects.create(
        user=member_user,
        organization=org_a,
        role=OrganizationRoles.WORKSPACE_MEMBER,
        level=Level.WORKSPACE_MEMBER,
        is_active=True,
    )
    WorkspaceMembership.no_workspace_objects.create(
        user=member_user,
        workspace=ws_a,
        role=OrganizationRoles.WORKSPACE_MEMBER,
        level=Level.WORKSPACE_MEMBER,
        organization_membership=mem,
        is_active=True,
    )
    member_client = WorkspaceAwareAPIClient()
    member_client.force_authenticate(user=member_user)
    member_client.set_workspace(ws_a)

    res_a = admin_a.post(
        OAUTH_CLIENTS_URL,
        {
            "client_group": "slack",
            "client_id": "slack-a",
            "client_secret": "secret-a-only",
        },
        format="json",
    )
    assert res_a.status_code == 201
    cred_a_id = res_a.json()["result"]["id"]

    res_b = admin_b.post(
        OAUTH_CLIENTS_URL,
        {
            "client_group": "linear",
            "client_id": "linear-b",
            "client_secret": "secret-b-only",
        },
        format="json",
    )
    assert res_b.status_code == 201
    cred_b_id = res_b.json()["result"]["id"]

    # Org A sees only Org A's row and never Org B's row
    list_a = admin_a.get(OAUTH_CLIENTS_URL).json()
    ids_a = {item["id"] for item in list_a["results"]}
    assert cred_a_id in ids_a
    assert cred_b_id not in ids_a

    # Org B cannot read, rotate, or delete Org A's OAuth client
    assert admin_b.get(f"{OAUTH_CLIENTS_URL}{cred_a_id}/").status_code == 404
    assert (
        admin_b.post(
            f"{OAUTH_CLIENTS_URL}{cred_a_id}/rotate/",
            {"client_secret": "hijack"},
            format="json",
        ).status_code
        == 404
    )
    assert admin_b.delete(f"{OAUTH_CLIENTS_URL}{cred_a_id}/").status_code == 404

    # Regular member cannot read or write OAuth clients (403)
    assert member_client.get(OAUTH_CLIENTS_URL).status_code == 403
    assert (
        member_client.post(
            OAUTH_CLIENTS_URL,
            {
                "client_group": "hubspot",
                "client_id": "hs-member",
                "client_secret": "secret-member",
            },
            format="json",
        ).status_code
        == 403
    )


def test_organization_none_refused_and_anthropic_claude_oauth_rejected():
    _, _, user, admin = _make_org_and_client()
    factory = APIRequestFactory()
    raw_get = factory.get(OAUTH_CLIENTS_URL)
    req_get = Request(raw_get)
    req_get.user = user
    req_get.organization = None  # type: ignore[attr-defined]  # mirrors request org middleware attribute
    view_instance = OAuthClientListView()
    view_instance.request = req_get
    resp = view_instance.get(req_get)
    assert resp.status_code == 400

    for forbidden in ("anthropic", "claude", "claude-ai"):
        refused = admin.post(
            OAUTH_CLIENTS_URL,
            {
                "client_group": forbidden,
                "client_id": "cid-1",
                "client_secret": "csec-1",
            },
            format="json",
        )
        assert refused.status_code == 400


def test_server_scoped_oauth_client_requires_active_server_and_beats_group_in_resolve(
    monkeypatch, tmp_path
):
    org, _, user, admin = _make_org_and_client()

    # Non-existent server_id returns 404
    missing_srv = admin.post(
        OAUTH_CLIENTS_URL,
        {
            "server_id": "missing-srv",
            "client_id": "srv-cid",
            "client_secret": "srv-secret",
        },
        format="json",
    )
    assert missing_srv.status_code == 404

    _seed_mcp_server(org, "my-github", "https://api.githubcopilot.com/mcp")

    # Configure platform file fallback
    clients_file = tmp_path / "clients.json"
    clients_file.write_text(
        json.dumps(
            {"github": {"client_id": "plat-gh", "client_secret": "plat-secret"}}
        ),
        encoding="utf-8",
    )
    clients_file.chmod(0o600)
    monkeypatch.setenv(oauth_clients.CLIENTS_FILE_ENV, str(clients_file))

    # 1. With no org client, resolves platform client from file
    plat_ref = oauth_clients.resolve(
        org,
        "github",
        "github",
        token_url="https://github.com/login/oauth/access_token",
        revocation_url=None,
    )
    assert plat_ref is not None
    assert plat_ref.source == "platform"
    assert plat_ref.origin == "file"
    assert plat_ref.token_exchange_secret() == "plat-secret"
    assert "plat-secret" not in repr(plat_ref)

    # 2. Group-scoped org client beats platform client
    vault.create_oauth_client(
        org,
        client_group="github",
        client_id="org-group-gh",
        client_secret=vault.SealedSecret("org-group-secret"),
        actor=user,
    )
    group_ref = oauth_clients.resolve(
        org,
        "github",
        "github",
        token_url="https://github.com/login/oauth/access_token",
        revocation_url=None,
        server_id="my-github",
    )
    assert group_ref is not None
    assert group_ref.source == "org"
    assert group_ref.origin == "group"
    assert group_ref.token_exchange_secret() == "org-group-secret"

    # 3. Server-scoped org client beats group-scoped org client
    vault.create_oauth_client(
        org,
        server_id="my-github",
        client_id="org-server-gh",
        client_secret=vault.SealedSecret("org-server-secret"),
        actor=user,
    )
    srv_ref = oauth_clients.resolve(
        org,
        "github",
        "github",
        token_url="https://github.com/login/oauth/access_token",
        revocation_url=None,
        server_id="my-github",
    )
    assert srv_ref is not None
    assert srv_ref.source == "org"
    assert srv_ref.origin == "server"
    assert srv_ref.token_exchange_secret() == "org-server-secret"

    # 4. Platform client is withheld when token_url host depends on a URL variable
    other_org, _, _, _ = _make_org_and_client()
    withheld = oauth_clients.resolve(
        other_org,
        "github",
        "github",
        token_url="https://{tenant}.example.com/oauth/token",
        revocation_url=None,
    )
    assert withheld is None
    with pytest.raises(oauth_clients.OrgClientRequired):
        oauth_clients.pick_registration_method(
            "github",
            ["preregistered"],
            None,
            token_url="https://{tenant}.example.com/oauth/token",
            revocation_url=None,
        )


def test_unsaved_organization_rejected_in_resolve():
    unsaved = Organization(name="UnsavedOrg")
    with pytest.raises(oauth_clients.ConnectorOAuthClientError):
        oauth_clients.resolve(
            unsaved,
            "github",
            "github",
            token_url="https://github.com/login/oauth/access_token",
            revocation_url=None,
        )
