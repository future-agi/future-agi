"""Integration tests for the MCP credential vault, upstream probe, lifecycle, and secret migration."""

import uuid
from io import StringIO
from unittest.mock import MagicMock, patch

import pytest
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import IntegrityError, transaction
from django.utils import timezone

from accounts.models import Organization, User
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.workspace import Workspace, WorkspaceMembership
from agentcc.models import AgentccMCPCredential, AgentccOrgConfig
from agentcc.services import config_push, org_config_secrets
from agentcc.services import mcp_credentials as vault
from agentcc.services.credential_manager import ENCRYPTED_PREFIX, encrypt_token
from agentcc.services.gateway_admin import mcp_probe as gateway_probe
from agentcc.services.gateway_client import GatewayClientError
from agentcc.tests.test_managed_credits_key_scope import (
    DENIED_TOOL_CALLERS,
    _denied_tool_client,
    _key_client,
)
from conftest import WorkspaceAwareAPIClient
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.tests.sign_in import sign_in

pytestmark = [pytest.mark.integration, pytest.mark.api, pytest.mark.django_db]

CREDENTIALS_URL = "/agentcc/mcp/credentials/"
PROBE_URL = "/agentcc/mcp/probe/"


def _make_org_and_client(role=OrganizationRoles.ADMIN, level=Level.ADMIN):
    org = Organization.objects.create(name=f"VaultOrg-{uuid.uuid4().hex[:8]}")
    ws = Workspace.objects.create(
        name=f"VaultWS-{uuid.uuid4().hex[:8]}", organization=org
    )
    user = User.objects.create_user(
        email=f"vault-{uuid.uuid4().hex[:8]}@futureagi.com",
        name="Vault User",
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


def _seed_mcp_config(org, servers=None, managed_tools=None, version=1):
    mcp = {"servers": servers or {}}
    if managed_tools is not None:
        mcp["managed_tools"] = managed_tools
    cfg = AgentccOrgConfig(
        organization=org,
        version=version,
        is_active=True,
        mcp=mcp,
    )
    cfg.disable_auto_workspace_assignment = True  # type: ignore[attr-defined]
    cfg.save()
    return cfg


def test_model_refuses_plaintext_and_fake_prefix_at_rest():
    org, _, _, _ = _make_org_and_client()
    for bad in ("plain-secret", f"{ENCRYPTED_PREFIX}not-a-real-fernet-token"):
        row = AgentccMCPCredential(
            organization=org,
            server_id="github",
            scope=AgentccMCPCredential.Scope.SHARED,
            kind=AgentccMCPCredential.Kind.BEARER,
            encrypted_secret=bad,
        )
        with pytest.raises(ValidationError):
            row.save()


def test_model_enforces_one_active_shared_credential_and_scope_check():
    org, _, user, _ = _make_org_and_client()
    ciphertext = encrypt_token("tok-1")
    AgentccMCPCredential.objects.create(
        organization=org,
        server_id="github",
        scope=AgentccMCPCredential.Scope.SHARED,
        kind=AgentccMCPCredential.Kind.BEARER,
        encrypted_secret=ciphertext,
    )
    with pytest.raises(IntegrityError):
        with transaction.atomic():
            AgentccMCPCredential.objects.create(
                organization=org,
                server_id="github",
                scope=AgentccMCPCredential.Scope.SHARED,
                kind=AgentccMCPCredential.Kind.BEARER,
                encrypted_secret=ciphertext,
            )

    # scope=user with user=None violates check constraint
    with pytest.raises(IntegrityError):
        with transaction.atomic():
            AgentccMCPCredential.objects.create(
                organization=org,
                server_id="slack",
                scope=AgentccMCPCredential.Scope.USER,
                user=None,
                kind=AgentccMCPCredential.Kind.BEARER,
                encrypted_secret=ciphertext,
            )

    # scope=user with user set succeeds
    personal = AgentccMCPCredential.objects.create(
        organization=org,
        server_id="slack",
        scope=AgentccMCPCredential.Scope.USER,
        user=user,
        kind=AgentccMCPCredential.Kind.BEARER,
        encrypted_secret=ciphertext,
    )
    assert personal.user_id == user.pk


def test_credentials_crud_rotate_revoke_and_tenant_isolation():
    org_a, _, user_a, client_a = _make_org_and_client(
        role=OrganizationRoles.ADMIN, level=Level.ADMIN
    )
    org_b, _, _, client_b = _make_org_and_client(
        role=OrganizationRoles.ADMIN, level=Level.ADMIN
    )
    _seed_mcp_config(
        org_a,
        servers={
            "github": {"url": "https://mcp.github.example/v1", "transport": "http"}
        },
    )
    _seed_mcp_config(
        org_b,
        servers={
            "github": {"url": "https://mcp.github.example/v1", "transport": "http"}
        },
    )

    secret_val = "ghp-synthetic-secret-value-001"
    with (
        patch("agentcc.services.config_push.push_org_config", return_value=True),
        patch(
            "agentcc.services.gateway_admin.mcp_credentials.purge", return_value=True
        ),
    ):
        resp_a = client_a.post(
            CREDENTIALS_URL,
            {
                "server_id": "github",
                "kind": "bearer",
                "value": secret_val,
                "label": "Org A token",
            },
            format="json",
        )
        assert resp_a.status_code == 201, resp_a.content
        body_a = resp_a.json()["result"]
        cred_a_id = body_a["id"]
        assert body_a["server_id"] == "github"
        assert body_a["kind"] == "bearer"
        assert body_a["status"] == "active"
        assert body_a["version"] == 1
        assert body_a["has_value"] is True
        assert body_a["gateway_synced"] is True
        assert secret_val not in resp_a.content.decode()

        # Seed a credential in org B and an oauth_client row in org A (excluded from list)
        resp_b = client_b.post(
            CREDENTIALS_URL,
            {"server_id": "github", "kind": "bearer", "value": "org-b-secret-002"},
            format="json",
        )
        assert resp_b.status_code == 201
        cred_b_id = resp_b.json()["result"]["id"]

        AgentccMCPCredential.objects.create(
            organization=org_a,
            server_id="server:github",
            scope=AgentccMCPCredential.Scope.SHARED,
            kind=AgentccMCPCredential.Kind.OAUTH_CLIENT,
            encrypted_secret=encrypt_token("oauth-client-secret"),
        )

        # List for org A returns org A's credential and excludes org B's and oauth_client rows
        list_a = client_a.get(CREDENTIALS_URL)
        assert list_a.status_code == 200
        ids_a = [item["id"] for item in list_a.json()["results"]]
        assert cred_a_id in ids_a
        assert cred_b_id not in ids_a
        assert len(ids_a) == 1
        assert secret_val not in list_a.content.decode()

        # Cross-org rotate and delete return 404
        assert (
            client_b.post(
                f"{CREDENTIALS_URL}{cred_a_id}/rotate/",
                {"value": "new-val"},
                format="json",
            ).status_code
            == 404
        )
        assert client_b.delete(f"{CREDENTIALS_URL}{cred_a_id}/").status_code == 404

        # Rotate in org A increments version
        rot = client_a.post(
            f"{CREDENTIALS_URL}{cred_a_id}/rotate/",
            {"value": "ghp-rotated-secret-003"},
            format="json",
        )
        assert rot.status_code == 200, rot.content
        assert rot.json()["result"]["version"] == 2
        assert rot.json()["result"]["rotated_at"] is not None

        # Revoke in org A marks status revoked
        rev = client_a.delete(f"{CREDENTIALS_URL}{cred_a_id}/")
        assert rev.status_code == 200, rev.content
        assert rev.json()["result"]["status"] == "revoked"
        row = AgentccMCPCredential.objects.get(pk=cred_a_id)
        assert row.status == AgentccMCPCredential.Status.REVOKED


def test_member_can_list_but_cannot_write_credentials():
    org, ws, _, admin_client = _make_org_and_client(
        role=OrganizationRoles.ADMIN, level=Level.ADMIN
    )
    _seed_mcp_config(
        org,
        servers={
            "linear": {"url": "https://mcp.linear.example/mcp", "transport": "http"}
        },
    )
    member = User.objects.create_user(
        email=f"member-{uuid.uuid4().hex[:8]}@futureagi.com",
        name="Member",
        organization=org,
        organization_role=OrganizationRoles.MEMBER,
    )
    mem_rel = OrganizationMembership.no_workspace_objects.create(
        user=member,
        organization=org,
        role=OrganizationRoles.MEMBER,
        level=Level.MEMBER,
        is_active=True,
    )
    WorkspaceMembership.no_workspace_objects.create(
        user=member,
        workspace=ws,
        role=OrganizationRoles.WORKSPACE_MEMBER,
        level=Level.WORKSPACE_MEMBER,
        organization_membership=mem_rel,
        is_active=True,
    )
    member_client = WorkspaceAwareAPIClient()
    member_client.force_authenticate(user=member)
    member_client.set_workspace(ws)

    assert member_client.get(CREDENTIALS_URL).status_code == 200
    assert (
        member_client.post(
            CREDENTIALS_URL,
            {"server_id": "linear", "kind": "bearer", "value": "tok"},
            format="json",
        ).status_code
        == 403
    )


def test_create_rejects_mask_ciphertext_and_unknown_server():
    org, _, _, client = _make_org_and_client()
    _seed_mcp_config(
        org,
        servers={
            "linear": {"url": "https://mcp.linear.example/mcp", "transport": "http"}
        },
    )
    with patch("agentcc.services.config_push.push_org_config", return_value=True):
        # Unknown server -> 404
        resp_missing = client.post(
            CREDENTIALS_URL,
            {"server_id": "missing", "kind": "bearer", "value": "tok"},
            format="json",
        )
        assert resp_missing.status_code == 404

        # enc:: prefix -> 400
        resp_enc = client.post(
            CREDENTIALS_URL,
            {"server_id": "linear", "kind": "bearer", "value": encrypt_token("tok")},
            format="json",
        )
        assert resp_enc.status_code == 400

        # Read-back mask sentinel -> 400
        resp_mask = client.post(
            CREDENTIALS_URL,
            {
                "server_id": "linear",
                "kind": "bearer",
                "value": f"{org_config_secrets.MASK_STEM}0123456789abcdef",
            },
            format="json",
        )
        assert resp_mask.status_code == 400


@pytest.fixture(params=[Level.OWNER, Level.ADMIN])
def managed_credential(request):
    level = request.param
    role = Level.LEVEL_TO_ORG_STRING[level]
    org, ws, admin, client = _make_org_and_client(role, level)
    _seed_mcp_config(org, managed_tools={"enabled": True, "credentials": {}})
    with (
        patch.object(config_push, "push_org_config", return_value=True) as push,
        patch(
            "agentcc.services.gateway_admin.mcp_credentials.purge", return_value=True
        ) as purge,
    ):
        created = client.post(
            CREDENTIALS_URL,
            {"server_id": "fagi.web", "kind": "bearer", "value": "byok-web-key"},
            format="json",
        )
        assert created.status_code == 201, created.content
        client.stop_workspace_injection()
        push.reset_mock()
        purge.reset_mock()
        yield org, ws, admin, created.json()["result"]["id"], push, purge


@pytest.mark.parametrize("caller", DENIED_TOOL_CALLERS)
def test_use_managed_refusal_keeps_credential_and_config(managed_credential, caller):
    org, ws, admin, cred_id, push, purge = managed_credential
    client, code = _denied_tool_client(admin, ws, caller)
    versions = AgentccOrgConfig._base_manager.filter(organization=org).order_by("pk")
    before = list(versions.values())
    credentials = AgentccMCPCredential._base_manager.filter(pk=cred_id)
    original = credentials.values().get()
    assert original["status"] == AgentccMCPCredential.Status.ACTIVE

    with patch.object(vault, "use_managed", wraps=vault.use_managed) as move:
        response = client.post(
            f"{CREDENTIALS_URL}fagi.web/use-managed/", {}, format="json"
        )

    assert response.status_code == 403, response.content
    assert response.json()["code"] == code
    move.assert_not_called()
    assert credentials.values().get() == original
    assert list(versions.values()) == before
    push.assert_not_called()
    purge.assert_not_called()


@pytest.mark.parametrize("credential", ["session", "system"])
def test_use_managed_revokes_fagi_credential_and_rejects_non_managed(
    managed_credential, credential
):
    org, ws, admin, cred_id, _, _ = managed_credential
    if credential == "session":
        client = sign_in(admin, workspace=ws)
    else:
        client = _key_client(None, ws, kind="system")

    moved = client.post(f"{CREDENTIALS_URL}fagi.web/use-managed/", {}, format="json")
    assert moved.status_code == 200, moved.content
    result = moved.json()["result"]
    assert result["server_id"] == "fagi.web"
    assert cred_id in result["revoked"]
    assert (
        AgentccMCPCredential.objects.get(pk=cred_id).status
        == AgentccMCPCredential.Status.REVOKED
    )
    active = AgentccOrgConfig.no_workspace_objects.get(organization=org, is_active=True)
    assert "fagi.web" not in active.mcp["managed_tools"]["credentials"]

    bad = client.post(f"{CREDENTIALS_URL}github/use-managed/", {}, format="json")
    assert bad.status_code == 400


def test_probe_with_vault_credential_origin_binding_and_errors():
    org_a, _, _, client_a = _make_org_and_client()
    org_b, _, _, client_b = _make_org_and_client()
    server_url = "https://mcp.acme.example/sse"
    _seed_mcp_config(org_a, servers={"acme": {"url": server_url, "transport": "http"}})

    with patch("agentcc.services.config_push.push_org_config", return_value=True):
        created = client_a.post(
            CREDENTIALS_URL,
            {"server_id": "acme", "kind": "bearer", "value": "probe-token-99"},
            format="json",
        )
        assert created.status_code == 201
        cred_id = created.json()["result"]["id"]

    probe_ok = {
        "ok": True,
        "latency_ms": 42,
        "tool_count": 3,
        "error": None,
    }
    with patch(
        "agentcc.services.gateway_admin.mcp_probe.probe", return_value=probe_ok
    ) as mocked:
        # Matching origin succeeds and forwards decrypted auth
        resp = client_a.post(
            PROBE_URL,
            {"url": server_url, "credential_id": cred_id},
            format="json",
        )
        assert resp.status_code == 200, resp.content
        assert resp.json()["result"]["ok"] is True
        assert mocked.call_count == 1
        assert mocked.call_args.kwargs["auth"] == {
            "type": "bearer",
            "header": "Authorization",
            "value": "probe-token-99",
        }

        # Different origin is refused before calling gateway
        mocked.reset_mock()
        mismatch = client_a.post(
            PROBE_URL,
            {"url": "https://evil.example/sse", "credential_id": cred_id},
            format="json",
        )
        assert mismatch.status_code == 400
        assert mocked.call_count == 0

        # Cross-org credential_id returns 404
        cross = client_b.post(
            PROBE_URL,
            {"url": server_url, "credential_id": cred_id},
            format="json",
        )
        assert cross.status_code == 404

        # Both credential_id and auth refused (400)
        both = client_a.post(
            PROBE_URL,
            {
                "url": server_url,
                "credential_id": cred_id,
                "auth": {"type": "bearer", "value": "inline"},
            },
            format="json",
        )
        assert both.status_code == 400

    # GatewayClientError -> 502; ProbeRefused -> 400
    with patch(
        "agentcc.services.gateway_admin.mcp_probe.probe",
        side_effect=GatewayClientError("down", status_code=503),
    ):
        assert (
            client_a.post(PROBE_URL, {"url": server_url}, format="json").status_code
            == 502
        )

    with patch(
        "agentcc.services.gateway_admin.mcp_probe.probe",
        side_effect=gateway_probe.ProbeRefused("bad url", status_code=400),
    ):
        assert (
            client_a.post(PROBE_URL, {"url": server_url}, format="json").status_code
            == 400
        )


def test_clear_mcp_secrets_and_migrate_secrets_command():
    org, _, _, _ = _make_org_and_client()
    legacy_auth = {"type": "bearer", "token": encrypt_token("legacy-tok-42")}
    raw_mcp = {
        "servers": {
            "legacy": {
                "url": "https://legacy.example/mcp",
                "auth": legacy_auth,
            }
        }
    }
    cleared = org_config_secrets.clear_mcp_secrets(raw_mcp)
    assert cleared["servers"]["legacy"]["auth"]["token"] == "legacy-tok-42"
    # Input is never mutated
    assert legacy_auth["token"].startswith(ENCRYPTED_PREFIX)

    _seed_mcp_config(org, servers=raw_mcp["servers"])

    # --check fails while inline secret exists
    with pytest.raises(CommandError):
        call_command(
            "agentcc_mcp_migrate_secrets",
            "--check",
            "--servers-before",
            timezone.now().isoformat(),
            stdout=StringIO(),
        )

    # --apply moves inline secret to vault and strips it from org config
    out = StringIO()
    with patch("agentcc.services.config_push.push_org_config", return_value=True):
        call_command(
            "agentcc_mcp_migrate_secrets",
            "--apply",
            "--servers-before",
            timezone.now().isoformat(),
            stdout=out,
        )

    creds = list(
        AgentccMCPCredential.objects.filter(organization=org, server_id="legacy")
    )
    assert len(creds) == 1
    assert creds[0].status == AgentccMCPCredential.Status.ACTIVE

    active_cfg = AgentccOrgConfig.no_workspace_objects.get(
        organization=org, is_active=True
    )
    assert vault.config_secrets(active_cfg.mcp) == {}
    assert active_cfg.mcp["servers"]["legacy"]["credential"]["credential_id"] == str(
        creds[0].pk
    )

    # --check now passes cleanly
    call_command(
        "agentcc_mcp_migrate_secrets",
        "--check",
        "--servers-before",
        timezone.now().isoformat(),
        stdout=StringIO(),
    )


def test_config_push_assembles_vault_secrets_and_preserves_unmigrated_inline_auth():
    org, _, _, client = _make_org_and_client()
    legacy_auth = {"type": "bearer", "token": "legacy-inline-token"}
    other_inline_auth = {"type": "bearer", "token": "keep-inline-token"}
    _seed_mcp_config(
        org,
        servers={
            "srv": {"url": "https://mcp.example/sse", "auth": legacy_auth},
            "other": {"url": "https://other.example/sse", "auth": other_inline_auth},
        },
    )

    pushed: list[tuple[str, dict]] = []
    fake_gw = MagicMock()
    fake_gw.set_org_config.side_effect = lambda oid, payload: pushed.append(
        (str(oid), payload)
    )

    with patch("agentcc.services.config_push.get_gateway_client", return_value=fake_gw):
        resp = client.post(
            CREDENTIALS_URL,
            {
                "server_id": "srv",
                "kind": "api_key",
                "value": "sk-vault-live-1234",
                "header_name": "X-API-Key",
            },
            format="json",
        )
        assert resp.status_code == 201
        body = resp.json()["result"]
        assert body["gateway_synced"] is True
        cred_id = body["id"]

        assert len(pushed) == 1
        pushed_oid, pushed_payload = pushed[-1]
        assert pushed_oid == str(org.pk)
        srv_pushed = pushed_payload["mcp"]["servers"]["srv"]
        assert "auth" not in srv_pushed
        assert srv_pushed["credential"]["credential_id"] == cred_id
        assert srv_pushed["credential"]["state"] == "active"
        assert srv_pushed["credential"]["secret"] == {
            "type": "api_key",
            "header": "X-API-Key",
            "value": "sk-vault-live-1234",
        }
        # An unmigrated server keeps its inline auth intact in the pushed payload.
        assert pushed_payload["mcp"]["servers"]["other"]["auth"] == other_inline_auth

        # Stored active config stays secret-free.
        active_cfg = AgentccOrgConfig.no_workspace_objects.get(
            organization=org, is_active=True
        )
        assert "secret" not in active_cfg.mcp["servers"]["srv"]["credential"]
        assert "sk-vault-live-1234" not in str(active_cfg.mcp)

        # Managed tool credentials also assemble into managed_tools.credentials.
        fagi_resp = client.post(
            CREDENTIALS_URL,
            {
                "server_id": "fagi.exa",
                "kind": "api_key",
                "value": "exa-secret-9999",
                "header_name": "Authorization",
            },
            format="json",
        )
        assert fagi_resp.status_code == 201
        assert fagi_resp.json()["result"]["gateway_synced"] is True
        fagi_pushed = pushed[-1][1]["mcp"]["managed_tools"]["credentials"]["fagi.exa"]
        assert fagi_pushed["state"] == "active"
        assert fagi_pushed["secret"] == {
            "type": "api_key",
            "header": "Authorization",
            "value": "exa-secret-9999",
        }

        # Revoking removes the secret from the next pushed payload.
        rev = client.delete(f"{CREDENTIALS_URL}{cred_id}/")
        assert rev.status_code == 200
        srv_revoked = pushed[-1][1]["mcp"]["servers"]["srv"]["credential"]
        assert srv_revoked["state"] == "revoked"
        assert "secret" not in srv_revoked

        # Direct _build_payload on a migrated legacy server carries the secret too.
        AgentccOrgConfig.no_workspace_objects.filter(
            organization=org, is_active=True
        ).update(is_active=False)
        _seed_mcp_config(
            org,
            servers={
                "migrated": {
                    "url": "https://mig.example/mcp",
                    "auth": {"type": "bearer", "token": encrypt_token("mig-secret-77")},
                }
            },
            version=active_cfg.version + 10,
        )
        call_command(
            "agentcc_mcp_migrate_secrets",
            "--apply",
            "--servers-before",
            timezone.now().isoformat(),
            stdout=StringIO(),
        )
        mig_pushed = pushed[-1][1]["mcp"]["servers"]["migrated"]
        assert "auth" not in mig_pushed
        assert mig_pushed["credential"]["state"] == "active"
        assert mig_pushed["credential"]["secret"] == {
            "type": "bearer",
            "header": "Authorization",
            "value": "mig-secret-77",
        }
        # Stored active config after migrate stays secret-free; direct _build_payload matches.
        mig_active = AgentccOrgConfig.no_workspace_objects.get(
            organization=org, is_active=True
        )
        assert "secret" not in mig_active.mcp["servers"]["migrated"]["credential"]
        rebuilt = config_push._build_payload(str(org.pk), mig_active)
        assert (
            rebuilt["mcp"]["servers"]["migrated"]["credential"]["secret"]["value"]
            == "mig-secret-77"
        )
