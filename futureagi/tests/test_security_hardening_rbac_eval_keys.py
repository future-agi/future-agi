"""Security hardening regression tests for:
1. Code-eval outbound network / cloud metadata SSRF blocking.
2. Gateway org-config, provider-credential, and API-key RBAC enforcement.
3. Unaccepted cross-org invite isolation (no silent auto-accept).
4. Recursive guardrail secret encryption at rest and redaction on read.
5. Immediate gateway API key revocation on member removal and deactivation.
"""

import importlib.util
import sys
import types
import uuid
from pathlib import Path
from unittest import mock

import pytest
from cryptography.fernet import Fernet
from rest_framework import status

from accounts.models import Organization, User, Workspace
from accounts.models.organization_invite import InviteStatus, OrganizationInvite
from accounts.models.organization_membership import OrganizationMembership
from accounts.services.token_service import issue_tokens
from agentcc.models import (
    AgentccAPIKey,
    AgentccOrgConfig,
    AgentccProviderCredential,
)
from agentcc.models.guardrail_policy import AgentccGuardrailPolicy
from agentcc.serializers.guardrail_policy import _decrypt_secrets
from agentcc.services.outbound_settings import ENCRYPTED_SENTINEL
from conftest import WorkspaceAwareAPIClient
from tfc.constants.levels import Level

ROOT = Path(__file__).resolve().parents[2]
CODE_EXECUTOR_SERVER = ROOT / "futureagi" / "code-executor" / "server.py"


def _load_code_executor():
    falcon = types.ModuleType("falcon")
    falcon.App = lambda: mock.Mock()
    with mock.patch.dict(sys.modules, {"falcon": falcon}):
        spec = importlib.util.spec_from_file_location(
            "sec_hardening_code_executor", CODE_EXECUTOR_SERVER
        )
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    return module


def _make_org_user(organization, workspace, role_name, level, *, email_prefix="user"):
    email = f"{email_prefix}-{uuid.uuid4().hex[:8]}@example.com"
    u = User.objects.create_user(
        email=email,
        password="TestPassword123!",
        organization=organization,
        organization_role=role_name,
        is_active=True,
    )
    OrganizationMembership.objects.update_or_create(
        user=u,
        organization=organization,
        defaults={"role": role_name, "level": level, "is_active": True},
    )
    return u


def _client_for(user, organization=None, workspace=None):
    client = WorkspaceAwareAPIClient()
    client.force_authenticate(user=user)
    if workspace is not None:
        client.set_workspace(workspace)
    elif organization is not None:
        ws = Workspace.objects.filter(organization=organization).first()
        if ws is not None:
            client.set_workspace(ws)
        client.credentials(HTTP_X_ORGANIZATION_ID=str(organization.id))
    return client


# ===========================================================================
# 1. Code Eval Cloud Metadata & Private Network SSRF Blocking
# ===========================================================================


class TestCodeEvalNetworkBlocking:
    def test_fallback_blocks_cloud_metadata_socket_connect(self):
        executor = _load_code_executor()
        code = (
            "import socket\n"
            "def evaluate(input):\n"
            '    s = socket.create_connection(("169.254.169.254", 80), timeout=1)\n'
            "    s.close()\n"
            "    return 1.0\n"
        )
        res = executor._execute_python_fallback(code, {"input": "hi"}, 10)
        assert res["status"] == "error", res
        assert "network" in res["data"].lower() or "disabled" in res["data"].lower()

    def test_fallback_blocks_cloud_metadata_urllib(self):
        executor = _load_code_executor()
        code = (
            "import urllib.request\n"
            "def evaluate(input):\n"
            "    req = urllib.request.Request(\n"
            '        "http://169.254.169.254/computeMetadata/v1/instance/zone",\n'
            '        headers={"Metadata-Flavor": "Google"},\n'
            "    )\n"
            "    urllib.request.urlopen(req, timeout=1)\n"
            "    return 1.0\n"
        )
        res = executor._execute_python_fallback(code, {"input": "hi"}, 10)
        assert res["status"] == "error", res
        assert "network" in res["data"].lower() or "disabled" in res["data"].lower()

    def test_fallback_blocks_loopback_and_internal_services(self):
        executor = _load_code_executor()
        code = (
            "import socket\n"
            "def evaluate(input):\n"
            '    socket.create_connection(("127.0.0.1", 5432), timeout=1)\n'
            "    return 1.0\n"
        )
        res = executor._execute_python_fallback(code, {"input": "hi"}, 10)
        assert res["status"] == "error", res
        assert "network" in res["data"].lower() or "disabled" in res["data"].lower()

    def test_fallback_allows_pure_computation(self):
        executor = _load_code_executor()
        code = (
            "import math\n"
            "def evaluate(input):\n"
            '    return {"score": float(math.isclose(1.0, 1.0)), "reason": str(input)}\n'
        )
        res = executor._execute_python_fallback(code, {"input": "ok"}, 10)
        assert res["status"] == "success", res
        assert res["data"]["result"] == 1.0

    def test_nsjail_command_isolates_network_by_default(self, tmp_path, monkeypatch):
        executor = _load_code_executor()
        monkeypatch.setattr(executor, "CODE_EXECUTOR_ALLOW_NETWORK", False)
        monkeypatch.setattr(executor, "NSJAIL_PATH", "/usr/local/bin/nsjail")
        cmd = executor._nsjail_command(
            str(tmp_path), [], ["/usr/bin/python3", "/sandbox/eval.py"]
        )
        assert "-N" not in cmd

    def test_local_sandbox_blocks_network_and_allows_computation(self, settings):
        from agentic_eval.core_evals.fi_utils import sandbox

        settings.CODE_EXECUTOR_LOCAL_FALLBACK = True
        settings.CLOUD_DEPLOYMENT = ""
        with mock.patch.object(sandbox, "_call_executor_service", return_value=None):
            bad_code = (
                "import urllib.request\n"
                "def evaluate(input):\n"
                '    urllib.request.urlopen("http://169.254.169.254/")\n'
                "    return 1\n"
            )
            bad_res = sandbox.execute_sandboxed_python(
                bad_code, {"input": "x"}, timeout=10
            )
            assert bad_res["status"] == "error", bad_res

            good_code = (
                "import urllib.parse\n"
                "def evaluate(input):\n"
                '    return {"score": 1.0, "host": urllib.parse.urlparse(input).hostname}\n'
            )
            good_res = sandbox.execute_sandboxed_python(
                good_code, {"input": "https://example.com/a"}, timeout=10
            )
            assert good_res["status"] == "success", good_res
            assert good_res["data"]["host"] == "example.com"


# ===========================================================================
# 2. Gateway Org Config & API Key RBAC Enforcement
# ===========================================================================


@pytest.mark.django_db
class TestGatewayRBACHardening:
    def test_member_and_viewer_cannot_write_org_config_but_admin_and_owner_can(
        self, organization, workspace
    ):
        owner = _make_org_user(
            organization, workspace, "Owner", Level.OWNER, email_prefix="gw-owner"
        )
        admin = _make_org_user(
            organization, workspace, "Admin", Level.ADMIN, email_prefix="gw-admin"
        )
        member = _make_org_user(
            organization, workspace, "Member", Level.MEMBER, email_prefix="gw-member"
        )
        viewer = _make_org_user(
            organization, workspace, "Viewer", Level.VIEWER, email_prefix="gw-viewer"
        )

        payload = {"cache": {"enabled": False}}

        with mock.patch(
            "agentcc.views.org_config.push_active_org_config",
            return_value=(True, 1),
        ):
            for denied_user in (member, viewer):
                resp = _client_for(denied_user, organization).post(
                    "/agentcc/org-configs/", payload, format="json"
                )
                assert resp.status_code == status.HTTP_403_FORBIDDEN, (
                    denied_user.organization_role,
                    resp.status_code,
                    resp.content,
                )

            for allowed_user in (admin, owner):
                resp = _client_for(allowed_user, organization).post(
                    "/agentcc/org-configs/", payload, format="json"
                )
                assert resp.status_code in (
                    status.HTTP_200_OK,
                    status.HTTP_201_CREATED,
                ), (allowed_user.organization_role, resp.status_code, resp.content)

    def test_member_cannot_lift_owner_key_limits_or_own_key_limits(
        self, organization, workspace
    ):
        owner = _make_org_user(
            organization, workspace, "Owner", Level.OWNER, email_prefix="k-owner"
        )
        admin = _make_org_user(
            organization, workspace, "Admin", Level.ADMIN, email_prefix="k-admin"
        )
        member = _make_org_user(
            organization, workspace, "Member", Level.MEMBER, email_prefix="k-member"
        )

        owner_key = AgentccAPIKey.no_workspace_objects.create(
            organization=organization,
            workspace=workspace,
            user=owner,
            gateway_key_id=f"gw-owner-{uuid.uuid4().hex[:8]}",
            name="owner-restricted-key",
            allowed_models=["openai/gpt-4o-mini"],
            status=AgentccAPIKey.ACTIVE,
        )
        member_key = AgentccAPIKey.no_workspace_objects.create(
            organization=organization,
            workspace=workspace,
            user=member,
            gateway_key_id=f"gw-member-{uuid.uuid4().hex[:8]}",
            name="member-restricted-key",
            allowed_models=["openai/gpt-4o-mini"],
            status=AgentccAPIKey.ACTIVE,
        )

        member_client = _client_for(member, organization)
        admin_client = _client_for(admin, organization)

        with mock.patch("agentcc.views.api_key.auth_bridge.update_key") as mock_upd:
            mock_upd.side_effect = lambda key, **kw: key

            # Member cannot PATCH owner key
            resp = member_client.patch(
                f"/agentcc/api-keys/{owner_key.id}/",
                {"allowed_models": []},
                format="json",
            )
            assert resp.status_code == status.HTTP_403_FORBIDDEN, resp.content
            mock_upd.assert_not_called()

            # Member cannot revoke or delete owner key
            rev_resp = member_client.post(f"/agentcc/api-keys/{owner_key.id}/revoke/")
            assert rev_resp.status_code == status.HTTP_403_FORBIDDEN, rev_resp.content

            del_resp = member_client.delete(f"/agentcc/api-keys/{owner_key.id}/")
            assert del_resp.status_code == status.HTTP_403_FORBIDDEN, del_resp.content

            # Member cannot lift own key model ACL
            own_acl_resp = member_client.patch(
                f"/agentcc/api-keys/{member_key.id}/",
                {"allowed_models": []},
                format="json",
            )
            assert own_acl_resp.status_code == status.HTTP_403_FORBIDDEN, (
                own_acl_resp.content
            )
            mock_upd.assert_not_called()

            # Admin CAN update owner key limits
            adm_resp = admin_client.patch(
                f"/agentcc/api-keys/{owner_key.id}/",
                {"allowed_models": ["openai/gpt-4o"]},
                format="json",
            )
            assert adm_resp.status_code == status.HTTP_200_OK, adm_resp.content
            mock_upd.assert_called_once()

    def test_member_cannot_modify_gateway_or_provider_credentials(
        self, organization, workspace
    ):
        member = _make_org_user(
            organization, workspace, "Member", Level.MEMBER, email_prefix="pc-member"
        )
        viewer = _make_org_user(
            organization, workspace, "Viewer", Level.VIEWER, email_prefix="pc-viewer"
        )
        cred = AgentccProviderCredential.no_workspace_objects.create(
            organization=organization,
            provider_name="openai",
            display_name="Org OpenAI",
            is_active=True,
        )
        for denied in (member, viewer):
            c = _client_for(denied, organization)
            assert (
                c.post(
                    "/agentcc/gateways/default/update-config/",
                    {"cache_enabled": True},
                    format="json",
                ).status_code
                == status.HTTP_403_FORBIDDEN
            )
            assert (
                c.patch(
                    f"/agentcc/provider-credentials/{cred.id}/",
                    {"display_name": "hijacked"},
                    format="json",
                ).status_code
                == status.HTTP_403_FORBIDDEN
            )
            assert (
                c.delete(f"/agentcc/provider-credentials/{cred.id}/").status_code
                == status.HTTP_403_FORBIDDEN
            )


# ===========================================================================
# 3. Unaccepted Cross-Org Invite Isolation
# ===========================================================================


@pytest.mark.django_db
class TestUnacceptedInviteOrgIsolation:
    def test_invited_existing_user_cannot_access_org_until_explicit_accept(
        self, organization, workspace
    ):
        owner_a = _make_org_user(
            organization, workspace, "Owner", Level.OWNER, email_prefix="inv-ownera"
        )
        org_b = Organization.objects.create(name=f"org-b-{uuid.uuid4().hex[:8]}")
        existing_user = _make_org_user(
            org_b, None, "Owner", Level.OWNER, email_prefix="inv-userb"
        )
        Workspace.objects.create(
            name="ws-b", organization=org_b, is_default=True, created_by=existing_user
        )

        # Owner A invites existing_user (active in Org B) into Org A
        owner_a_client = _client_for(owner_a, organization)
        inv_resp = owner_a_client.post(
            "/accounts/organization/invite/",
            {"emails": [existing_user.email], "org_level": Level.MEMBER},
            format="json",
        )
        assert inv_resp.status_code == status.HTTP_200_OK, inv_resp.content

        # Membership in Org A MUST stay inactive until explicit accept
        membership_a = OrganizationMembership.all_objects.get(
            user=existing_user, organization=organization
        )
        assert membership_a.is_active is False

        # GET /accounts/organizations/ must NOT auto-accept or expose Org A
        user_client = _client_for(existing_user, org_b)
        orgs_resp = user_client.get("/accounts/organizations/")
        assert orgs_resp.status_code == status.HTTP_200_OK, orgs_resp.content
        listed_org_ids = {o["id"] for o in orgs_resp.json()["result"]["organizations"]}
        assert str(organization.id) not in listed_org_ids
        assert str(org_b.id) in listed_org_ids

        # Re-checking DB: still inactive!
        membership_a.refresh_from_db()
        assert membership_a.is_active is False

        # Signing in (issue_tokens) must NOT silently auto-accept the invite
        issue_tokens(existing_user)
        membership_a.refresh_from_db()
        assert membership_a.is_active is False

        # Attempting to select/switch to Org A is forbidden (403)
        switch_resp = user_client.post(
            "/accounts/organizations/",
            {"organization_id": str(organization.id)},
            format="json",
        )
        assert switch_resp.status_code == status.HTTP_403_FORBIDDEN, switch_resp.content
        assert existing_user.can_access_organization(organization) is False

        # Explicit accept activates the membership and grants access
        invite = OrganizationInvite.objects.get(
            organization=organization,
            target_email=existing_user.email,
            status=InviteStatus.PENDING,
        )
        invite.accept(existing_user)

        membership_a.refresh_from_db()
        assert membership_a.is_active is True
        assert existing_user.can_access_organization(organization) is True

        orgs_after = user_client.get("/accounts/organizations/")
        assert orgs_after.status_code == status.HTTP_200_OK
        listed_after = {o["id"] for o in orgs_after.json()["result"]["organizations"]}
        assert str(organization.id) in listed_after


# ===========================================================================
# 4. Guardrail Partner-Key Encryption & Redaction
# ===========================================================================


@pytest.mark.django_db
class TestGuardrailSecretEncryptionAndMasking:
    def test_nested_and_misplaced_guardrail_keys_encrypted_and_never_returned_raw(
        self, organization, workspace, settings
    ):
        settings.INTEGRATION_ENCRYPTION_KEY = Fernet.generate_key().decode()
        settings.INTEGRATION_ENCRYPTION_KEY_EPHEMERAL = False

        admin = _make_org_user(
            organization, workspace, "Admin", Level.ADMIN, email_prefix="gr-admin"
        )
        member = _make_org_user(
            organization, workspace, "Member", Level.MEMBER, email_prefix="gr-member"
        )
        viewer = _make_org_user(
            organization, workspace, "Viewer", Level.VIEWER, email_prefix="gr-viewer"
        )

        admin_client = _client_for(admin, organization)

        # 1) update-guardrail refuses nested and misplaced plaintext partner keys
        for bad_cfg in (
            {"enabled": True, "config": {"api_key": "sentinel-nested-lakera"}},
            {"enabled": True, "api_key": "sentinel-misplaced-top"},
            {"enabled": True, "config": {"provider_api_key": "sentinel-provider-key"}},
            {"enabled": True, "config": {"auth": {"api_key": "sentinel-deep-nested"}}},
        ):
            r = admin_client.post(
                "/agentcc/gateways/default/update-guardrail/",
                {"name": "lakera-guard", "config": bad_cfg},
                format="json",
            )
            assert r.status_code == status.HTTP_400_BAD_REQUEST, (
                bad_cfg,
                r.status_code,
                r.content,
            )

        # 2) org-configs refuses misplaced top-level api_key on check (never stored)
        misplaced_resp = admin_client.post(
            "/agentcc/org-configs/",
            {
                "guardrails": {
                    "checks": {
                        "lakera-guard": {
                            "enabled": True,
                            "action": "block",
                            "api_key": "sentinel-misplaced-check-key-888",
                        }
                    }
                }
            },
            format="json",
        )
        assert misplaced_resp.status_code == status.HTTP_400_BAD_REQUEST

        # 3) org-configs encrypts nested partner keys (including provider_api_key & nested auth.api_key) at rest
        sentinels = [
            "sentinel-provider-api-key-999",
            "sentinel-lakera-key-888",
            "sentinel-deep-auth-key-777",
        ]
        with mock.patch(
            "agentcc.views.org_config.push_active_org_config",
            return_value=(True, 1),
        ):
            create_resp = admin_client.post(
                "/agentcc/org-configs/",
                {
                    "guardrails": {
                        "checks": {
                            "lakera-guard": {
                                "enabled": True,
                                "action": "block",
                                "config": {
                                    "api_key": sentinels[1],
                                    "provider_api_key": sentinels[0],
                                    "auth": {"api_key": sentinels[2]},
                                },
                            }
                        }
                    }
                },
                format="json",
            )
        assert create_resp.status_code in (
            status.HTTP_200_OK,
            status.HTTP_201_CREATED,
        ), create_resp.content

        cfg = (
            AgentccOrgConfig.no_workspace_objects.filter(
                organization=organization, is_active=True
            )
            .order_by("-version")
            .first()
        )
        assert cfg is not None
        raw_db_text = str(cfg.guardrails)
        for s in sentinels:
            assert s not in raw_db_text, f"Plaintext secret {s} leaked into DB row!"

        check_stored = cfg.guardrails["checks"]["lakera-guard"]
        assert check_stored["config"]["api_key"] == ENCRYPTED_SENTINEL
        assert check_stored["config"]["provider_api_key"] == ENCRYPTED_SENTINEL
        assert check_stored["config"]["auth"]["api_key"] == ENCRYPTED_SENTINEL

        # Encrypted at rest via CredentialManager
        policy = AgentccGuardrailPolicy.no_workspace_objects.get(
            organization=organization, name="__ui_guardrails__", deleted=False
        )
        decrypted = _decrypt_secrets(policy.encrypted_check_configs)
        assert decrypted["lakera-guard"]["provider_api_key"] == sentinels[0]
        assert decrypted["lakera-guard"]["api_key"] == sentinels[1]
        assert decrypted["lakera-guard"]["auth"]["api_key"] == sentinels[2]

        # 3) Member, Viewer, and Admin NEVER receive raw secrets on read
        for reader in (member, viewer, admin):
            rc = _client_for(reader, organization)
            for url in (
                "/agentcc/org-configs/",
                "/agentcc/org-configs/active/",
                "/agentcc/gateways/default/config/",
            ):
                resp = rc.get(url)
                assert resp.status_code == status.HTTP_200_OK, (url, resp.status_code)
                body = resp.content.decode("utf-8", errors="replace")
                for s in sentinels:
                    assert s not in body, (
                        f"Plaintext secret {s} returned by {url} to {reader.organization_role}"
                    )

    def test_check_names_are_never_taken_for_credential_fields(self):
        from agentcc.services.org_config_secrets import (
            contains_plaintext_guardrail_secret,
            mask_guardrail_secrets,
        )

        guardrails = {
            "checks": {
                "secret-detection": {"enabled": True, "action": "block"},
                "token-limit": {
                    "enabled": True,
                    "config": {"max": 5, "api_key": "sentinel-unit-check-key"},
                },
            },
            "key_policies": [
                {"name": "p1", "checks": {"secret-detection": {"enabled": True}}}
            ],
        }

        masked = mask_guardrail_secrets(guardrails)

        assert masked["checks"]["secret-detection"] == {
            "enabled": True,
            "action": "block",
        }
        assert masked["checks"]["token-limit"]["enabled"] is True
        assert masked["checks"]["token-limit"]["config"] == {
            "max": 5,
            "api_key": ENCRYPTED_SENTINEL,
        }
        assert masked["key_policies"][0]["checks"]["secret-detection"] == {
            "enabled": True
        }
        assert not contains_plaintext_guardrail_secret(
            {"checks": {"secret-detection": {"enabled": True}}}
        )
        assert contains_plaintext_guardrail_secret(guardrails)

    def test_non_credential_check_settings_are_kept_and_credentials_masked(self):
        from agentcc.services.org_config_secrets import (
            contains_plaintext_guardrail_secret,
            mask_guardrail_secrets,
        )

        settings_only = {
            "checks": {
                "secret-detection": {
                    "enabled": True,
                    "config": {"max_secrets": 3, "max_tokens": 512},
                },
                "futureagi": {"enabled": True, "config": {"auth": "gateway_service"}},
            }
        }
        assert mask_guardrail_secrets(settings_only) == settings_only
        assert not contains_plaintext_guardrail_secret(settings_only)

        with_credentials = {
            "checks": {
                "futureagi": {
                    "enabled": True,
                    "config": {"auth": "Bearer sentinel-auth-token-value"},
                },
                "partner": {
                    "enabled": True,
                    "config": {"auth": {"api_key": "sentinel-nested-auth"}},
                },
                "hex-auth": {"enabled": True, "config": {"auth": "ab" * 16}},
                "api_key": "sentinel-under-checks-map",
            }
        }
        masked = mask_guardrail_secrets(with_credentials)
        assert masked["checks"]["futureagi"]["config"]["auth"] == ENCRYPTED_SENTINEL
        assert masked["checks"]["hex-auth"]["config"]["auth"] == ENCRYPTED_SENTINEL
        assert contains_plaintext_guardrail_secret(
            {"checks": {"hex-auth": {"config": {"auth": "ab" * 16}}}}
        )
        assert contains_plaintext_guardrail_secret(
            {"checks": {"secret-detection": {"config": {"max_secrets": "ab" * 16}}}}
        )
        assert masked["checks"]["partner"]["config"]["auth"] == {
            "api_key": ENCRYPTED_SENTINEL
        }
        assert masked["checks"]["api_key"] == ENCRYPTED_SENTINEL
        assert contains_plaintext_guardrail_secret(with_credentials)

    def test_secret_detection_check_saves_with_its_settings(
        self, organization, workspace, settings
    ):
        settings.INTEGRATION_ENCRYPTION_KEY = Fernet.generate_key().decode()
        settings.INTEGRATION_ENCRYPTION_KEY_EPHEMERAL = False
        admin = _make_org_user(
            organization, workspace, "Admin", Level.ADMIN, email_prefix="sd-admin"
        )

        with mock.patch(
            "agentcc.views.org_config.push_active_org_config",
            return_value=(True, 1),
        ):
            resp = _client_for(admin, organization).post(
                "/agentcc/org-configs/",
                {
                    "guardrails": {
                        "checks": {
                            "secret-detection": {
                                "enabled": True,
                                "action": "block",
                                "config": {"max_secrets": 3},
                            },
                            "lakera-guard": {
                                "enabled": True,
                                "action": "block",
                                "config": {"api_key": "sentinel-sd-lakera-key"},
                            },
                        }
                    }
                },
                format="json",
            )
        assert resp.status_code in (
            status.HTTP_200_OK,
            status.HTTP_201_CREATED,
        ), resp.content

        cfg = (
            AgentccOrgConfig.no_workspace_objects.filter(
                organization=organization, is_active=True
            )
            .order_by("-version")
            .first()
        )
        checks = cfg.guardrails["checks"]
        assert checks["secret-detection"]["enabled"] is True
        assert checks["secret-detection"]["action"] == "block"
        assert checks["secret-detection"]["config"]["max_secrets"] == 3
        assert checks["lakera-guard"]["enabled"] is True
        assert checks["lakera-guard"]["config"]["api_key"] == ENCRYPTED_SENTINEL


# ===========================================================================
# 5. Deactivated / Removed User Gateway Key Revocation
# ===========================================================================


@pytest.mark.django_db(transaction=True)
class TestDeactivatedUserGatewayKeyRevocation:
    def test_member_remove_immediately_revokes_gateway_keys(
        self, organization, workspace
    ):
        owner = _make_org_user(
            organization, workspace, "Owner", Level.OWNER, email_prefix="rm-owner"
        )
        member = _make_org_user(
            organization, workspace, "Member", Level.MEMBER, email_prefix="rm-member"
        )

        member_key = AgentccAPIKey.no_workspace_objects.create(
            organization=organization,
            workspace=workspace,
            user=member,
            gateway_key_id=f"gw-rm-member-{uuid.uuid4().hex[:8]}",
            name="member-key",
            status=AgentccAPIKey.ACTIVE,
        )
        owner_key = AgentccAPIKey.no_workspace_objects.create(
            organization=organization,
            workspace=workspace,
            user=owner,
            gateway_key_id=f"gw-rm-owner-{uuid.uuid4().hex[:8]}",
            name="owner-key",
            status=AgentccAPIKey.ACTIVE,
        )

        mock_client = mock.Mock()
        with mock.patch(
            "agentcc.services.auth_bridge.get_gateway_client",
            return_value=mock_client,
        ):
            resp = _client_for(owner, organization).delete(
                "/accounts/organization/members/remove/",
                {"user_id": str(member.id)},
                format="json",
            )
        assert resp.status_code == status.HTTP_200_OK, resp.content

        member_key.refresh_from_db()
        owner_key.refresh_from_db()
        assert member_key.status == AgentccAPIKey.REVOKED
        assert owner_key.status == AgentccAPIKey.ACTIVE
        mock_client.revoke_key.assert_called_once_with(member_key.gateway_key_id)

    def test_user_deactivate_immediately_revokes_gateway_keys(
        self, organization, workspace
    ):
        owner = _make_org_user(
            organization, workspace, "Owner", Level.OWNER, email_prefix="de-owner"
        )
        member = _make_org_user(
            organization, workspace, "Member", Level.MEMBER, email_prefix="de-member"
        )

        member_key = AgentccAPIKey.no_workspace_objects.create(
            organization=organization,
            workspace=workspace,
            user=member,
            gateway_key_id=f"gw-de-member-{uuid.uuid4().hex[:8]}",
            name="member-deact-key",
            status=AgentccAPIKey.ACTIVE,
        )

        mock_client = mock.Mock()
        with mock.patch(
            "agentcc.services.auth_bridge.get_gateway_client",
            return_value=mock_client,
        ):
            resp = _client_for(owner, organization).post(
                "/accounts/user/deactivate/",
                {"user_id": str(member.id)},
                format="json",
            )
        assert resp.status_code == status.HTTP_200_OK, resp.content

        member_key.refresh_from_db()
        assert member_key.status == AgentccAPIKey.REVOKED
        mock_client.revoke_key.assert_called_once_with(member_key.gateway_key_id)

    def test_user_delete_revokes_the_deleted_users_gateway_keys(
        self, api_client, organization, workspace
    ):
        owner = _make_org_user(
            organization, workspace, "Owner", Level.OWNER, email_prefix="del-owner"
        )
        member = _make_org_user(
            organization, workspace, "Member", Level.MEMBER, email_prefix="del-member"
        )
        member_key = AgentccAPIKey.no_workspace_objects.create(
            organization=organization,
            workspace=workspace,
            user=member,
            gateway_key_id=f"gw-del-member-{uuid.uuid4().hex[:8]}",
            name="member-delete-key",
            status=AgentccAPIKey.ACTIVE,
        )
        owner_key = AgentccAPIKey.no_workspace_objects.create(
            organization=organization,
            workspace=workspace,
            user=owner,
            gateway_key_id=f"gw-del-owner-{uuid.uuid4().hex[:8]}",
            name="owner-delete-key",
            status=AgentccAPIKey.ACTIVE,
        )

        mock_client = mock.Mock()
        with mock.patch(
            "agentcc.services.auth_bridge.get_gateway_client",
            return_value=mock_client,
        ):
            # No workspace on the request: the organization-level delete.
            api_client.force_authenticate(user=owner)
            resp = api_client.post(
                "/accounts/user/delete/",
                {"user_id": str(member.id)},
                format="json",
            )
        assert resp.status_code == status.HTTP_200_OK, resp.content
        assert resp.json()["result"]["level"] == "organization"

        member_key.refresh_from_db()
        owner_key.refresh_from_db()
        assert member_key.status == AgentccAPIKey.REVOKED
        assert owner_key.status == AgentccAPIKey.ACTIVE
        mock_client.revoke_key.assert_called_once_with(member_key.gateway_key_id)

    def test_user_delete_marks_keys_revoked_with_the_delete(
        self, api_client, organization, workspace
    ):
        """The deleted user's keys are revoked locally with the delete itself, so
        they stay revoked even when the gateway step after it does not run."""
        owner = _make_org_user(
            organization, workspace, "Owner", Level.OWNER, email_prefix="delm-owner"
        )
        member = _make_org_user(
            organization, workspace, "Member", Level.MEMBER, email_prefix="delm-member"
        )
        member_key = AgentccAPIKey.no_workspace_objects.create(
            organization=organization,
            workspace=workspace,
            user=member,
            gateway_key_id=f"gw-delm-member-{uuid.uuid4().hex[:8]}",
            name="member-delete-marked-key",
            status=AgentccAPIKey.ACTIVE,
        )

        gateway_step_target = "agentcc.services.auth_bridge.revoke_user_keys"
        with mock.patch(gateway_step_target) as gateway_step:
            api_client.force_authenticate(user=owner)
            resp = api_client.post(
                "/accounts/user/delete/",
                {"user_id": str(member.id)},
                format="json",
            )
        assert resp.status_code == status.HTTP_200_OK, resp.content
        assert resp.json()["result"]["level"] == "organization"
        gateway_step.assert_called_once()

        member_key.refresh_from_db()
        assert member_key.status == AgentccAPIKey.REVOKED
