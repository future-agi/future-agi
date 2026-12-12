"""Guardrail credentials saved via update-guardrail stay encrypted and masked.

Exercises the real HTTP endpoints (POST update-guardrail, GET gateway config,
GET org-configs list/detail/active/diff, POST org-configs), real PostgreSQL
persistence (AgentccOrgConfig + encrypted AgentccGuardrailPolicy), and real
config-push decryption (push_org_config -> _build_payload -> GatewayClient).
"""

import json
import socket
import uuid
from unittest.mock import patch

import pytest
from cryptography.fernet import Fernet
from django.db import DataError

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import WorkspaceMembership
from agentcc.models.guardrail_policy import AgentccGuardrailPolicy
from agentcc.models.org_config import AgentccOrgConfig
from agentcc.services import outbound_settings
from agentcc.services.outbound_settings import ENCRYPTED_SENTINEL
from conftest import WorkspaceAwareAPIClient
from integrations.services.credentials import CredentialManager
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles

GATEWAY = "/agentcc/gateways/default/"
GATEWAY_CONFIG = f"{GATEWAY}config/"
UPDATE_GUARDRAIL = f"{GATEWAY}update-guardrail/"
ORG_CONFIGS = "/agentcc/org-configs/"
ACTIVE = f"{ORG_CONFIGS}active/"
PUBLIC_ADDRESS = "104.18.6.192"

# Synthetic test values only.
LAKERA_KEY = "synthetic-lakera-key-0001"
BEDROCK_ACCESS = "synthetic-bedrock-access-0002"
BEDROCK_SECRET = "synthetic-bedrock-secret-0003"
BEDROCK_NEW_SECRET = "synthetic-bedrock-secret-0004"
FI_KEY = "synthetic-fi-api-key-0005"
FI_SECRET = "synthetic-fi-secret-key-0006"
OTHER_SECRET = "synthetic-other-policy-secret-0007"


@pytest.fixture(autouse=True)
def encryption_key(settings):
    settings.INTEGRATION_ENCRYPTION_KEY = Fernet.generate_key().decode()


@pytest.fixture
def public_dns(monkeypatch):
    def fake_getaddrinfo(host, port, *args, **kwargs):
        address = (PUBLIC_ADDRESS, port)
        return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", address)]

    monkeypatch.setattr(outbound_settings, "getaddrinfo", fake_getaddrinfo)


@pytest.fixture
def gateway_requests():
    with patch(
        "agentcc.services.gateway_client.GatewayClient._request",
        return_value={"status": "ok"},
    ) as request_mock:
        yield request_mock


@pytest.fixture
def viewer_client(organization, workspace):
    user = User.objects.create_user(
        email=f"viewer-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name="Workspace Viewer",
        organization=organization,
        organization_role=OrganizationRoles.MEMBER_VIEW_ONLY,
    )
    membership, _ = OrganizationMembership.no_workspace_objects.update_or_create(
        user=user,
        organization=organization,
        defaults={
            "role": OrganizationRoles.MEMBER_VIEW_ONLY,
            "level": Level.VIEWER,
            "is_active": True,
        },
    )
    WorkspaceMembership.no_workspace_objects.update_or_create(
        user=user,
        workspace=workspace,
        defaults={
            "role": OrganizationRoles.WORKSPACE_VIEWER,
            "level": Level.WORKSPACE_VIEWER,
            "organization_membership": membership,
            "is_active": True,
        },
    )
    client = WorkspaceAwareAPIClient()
    client.force_authenticate(user=user)
    client.set_workspace(workspace)
    return client


def _active(organization):
    return AgentccOrgConfig.no_workspace_objects.get(
        organization=organization, is_active=True, deleted=False
    )


def _ui_policy(organization):
    return AgentccGuardrailPolicy.no_workspace_objects.get(
        organization=organization, name="__ui_guardrails__", deleted=False
    )


def _pushed_guardrails(gateway_requests):
    puts = [
        call
        for call in gateway_requests.call_args_list
        if call.args and call.args[0] == "PUT"
    ]
    assert puts, "expected at least one gateway PUT config push"
    return puts[-1].kwargs["json_body"]["guardrails"]


def _assert_viewer_reads_hide_secrets(viewer_client, active_cfg, prev_cfg, secrets):
    urls = [
        GATEWAY_CONFIG,
        ACTIVE,
        ORG_CONFIGS,
        f"{ORG_CONFIGS}{active_cfg.id}/",
    ]
    if prev_cfg is not None:
        urls.append(f"{ORG_CONFIGS}{active_cfg.id}/diff/?compare_to={prev_cfg.id}")

    responses = {}
    for url in urls:
        response = viewer_client.get(url)
        assert response.status_code == 200, (url, response.content)
        body = response.content.decode()
        for secret in secrets:
            assert secret not in body, f"secret leaked in GET {url}"
        responses[url] = response.json()["result"]
    return responses


@pytest.mark.integration
@pytest.mark.api
class TestUpdateGuardrailCredentials:
    def test_rules_shape_encrypts_api_key_hides_from_viewer_and_pushes_to_gateway(
        self, auth_client, viewer_client, organization, gateway_requests
    ):
        v1 = AgentccOrgConfig.no_workspace_objects.create(
            organization=organization, version=1, is_active=True, guardrails={}
        )

        response = auth_client.post(
            UPDATE_GUARDRAIL,
            {
                "name": "lakera-guard",
                "config": {
                    "enabled": True,
                    "action": "block",
                    "threshold": 0.8,
                    "stage": "pre",
                    "mode": "sync",
                    "config": {
                        "provider": "lakera",
                        "api_key": LAKERA_KEY,
                    },
                },
            },
            format="json",
        )

        assert response.status_code == 200, response.content
        assert response.json()["result"]["gateway_synced"] is True
        assert LAKERA_KEY not in response.content.decode()

        active = _active(organization)
        ui_policy = _ui_policy(organization)
        assert active.version == 2
        assert LAKERA_KEY not in json.dumps(active.guardrails)
        rule = active.guardrails["rules"][0]
        assert rule["name"] == "lakera-guard"
        assert rule["config"]["api_key"] == ENCRYPTED_SENTINEL
        assert rule["_policy"] == str(ui_policy.id)

        decrypted = CredentialManager.decrypt(bytes(ui_policy.encrypted_check_configs))
        assert decrypted == {"lakera-guard": {"api_key": LAKERA_KEY}}

        pushed = _pushed_guardrails(gateway_requests)
        assert pushed["checks"]["lakera-guard"]["config"]["api_key"] == LAKERA_KEY

        reads = _assert_viewer_reads_hide_secrets(
            viewer_client, active, v1, [LAKERA_KEY]
        )
        gw_rule = reads[GATEWAY_CONFIG]["guardrails"]["rules"][0]
        assert gw_rule["config"]["api_key"] == ENCRYPTED_SENTINEL
        active_rule = reads[ACTIVE]["guardrails"]["rules"][0]
        assert active_rule["config"]["api_key"] == ENCRYPTED_SENTINEL

    def test_checks_map_shape_encrypts_api_key_hides_from_viewer_and_pushes_to_gateway(
        self, auth_client, viewer_client, organization, gateway_requests
    ):
        v1 = AgentccOrgConfig.no_workspace_objects.create(
            organization=organization,
            version=1,
            is_active=True,
            guardrails={
                "checks": {
                    "pii-detection": {
                        "enabled": True,
                        "action": "block",
                        "confidence_threshold": 0.8,
                        "config": {},
                    }
                }
            },
        )

        response = auth_client.post(
            UPDATE_GUARDRAIL,
            {
                "name": "lakera-guard",
                "config": {
                    "enabled": True,
                    "action": "block",
                    "threshold": 0.75,
                    "config": {
                        "provider": "lakera",
                        "api_key": LAKERA_KEY,
                    },
                },
            },
            format="json",
        )

        assert response.status_code == 200, response.content
        assert response.json()["result"]["gateway_synced"] is True

        active = _active(organization)
        ui_policy = _ui_policy(organization)
        assert LAKERA_KEY not in json.dumps(active.guardrails)
        stored = active.guardrails["checks"]["lakera-guard"]
        assert stored["config"]["api_key"] == ENCRYPTED_SENTINEL
        assert stored["_policy"] == str(ui_policy.id)
        assert stored["confidence_threshold"] == 0.75

        pushed = _pushed_guardrails(gateway_requests)
        assert pushed["checks"]["lakera-guard"]["config"]["api_key"] == LAKERA_KEY

        reads = _assert_viewer_reads_hide_secrets(
            viewer_client, active, v1, [LAKERA_KEY]
        )
        gw_check = reads[GATEWAY_CONFIG]["guardrails"]["checks"]["lakera-guard"]
        assert gw_check["config"]["api_key"] == ENCRYPTED_SENTINEL

    def test_checks_list_shape_encrypts_futureagi_keys_and_hides_from_viewer(
        self,
        auth_client,
        viewer_client,
        organization,
        gateway_requests,
        public_dns,
        settings,
    ):
        settings.BASE_URL = "https://platform.example.test"
        v1 = AgentccOrgConfig.no_workspace_objects.create(
            organization=organization,
            version=1,
            is_active=True,
            guardrails={
                "checks": [
                    {
                        "name": "futureagi-eval",
                        "enabled": True,
                        "action": "block",
                        "threshold": 0.8,
                        "config": {"provider": "futureagi", "eval_ids": ["7"]},
                    }
                ]
            },
        )

        response = auth_client.post(
            UPDATE_GUARDRAIL,
            {
                "name": "futureagi-eval",
                "config": {
                    "enabled": True,
                    "action": "warn",
                    "config": {
                        "provider": "futureagi",
                        "eval_ids": ["7"],
                        "base_url": "https://api.futureagi.com",
                        "api_key": FI_KEY,
                        "secret_key": FI_SECRET,
                    },
                },
            },
            format="json",
        )

        assert response.status_code == 200, response.content
        active = _active(organization)
        ui_policy = _ui_policy(organization)
        assert FI_KEY not in json.dumps(active.guardrails)
        assert FI_SECRET not in json.dumps(active.guardrails)
        stored = active.guardrails["checks"][0]
        assert stored["config"]["api_key"] == ENCRYPTED_SENTINEL
        assert stored["config"]["secret_key"] == ENCRYPTED_SENTINEL
        assert stored["_policy"] == str(ui_policy.id)

        pushed = _pushed_guardrails(gateway_requests)
        pushed_cfg = pushed["checks"]["futureagi-eval"]["config"]
        assert pushed_cfg["api_key"] == FI_KEY
        assert pushed_cfg["secret_key"] == FI_SECRET

        reads = _assert_viewer_reads_hide_secrets(
            viewer_client, active, v1, [FI_KEY, FI_SECRET]
        )
        gw_check = reads[GATEWAY_CONFIG]["guardrails"]["checks"][0]
        assert gw_check["config"]["api_key"] == ENCRYPTED_SENTINEL
        assert gw_check["config"]["secret_key"] == ENCRYPTED_SENTINEL

    def test_disabled_check_credentials_are_encrypted_and_hidden_from_viewer(
        self, auth_client, viewer_client, organization, gateway_requests
    ):
        v1 = AgentccOrgConfig.no_workspace_objects.create(
            organization=organization, version=1, is_active=True, guardrails={}
        )

        response = auth_client.post(
            UPDATE_GUARDRAIL,
            {
                "name": "lakera-guard",
                "config": {
                    "enabled": False,
                    "action": "block",
                    "config": {"provider": "lakera", "api_key": LAKERA_KEY},
                },
            },
            format="json",
        )

        assert response.status_code == 200, response.content
        active = _active(organization)
        assert LAKERA_KEY not in json.dumps(active.guardrails)
        assert active.guardrails["rules"][0]["config"]["api_key"] == ENCRYPTED_SENTINEL
        _assert_viewer_reads_hide_secrets(viewer_client, active, v1, [LAKERA_KEY])

    @pytest.mark.parametrize("shape", ["rules", "checks-map"])
    def test_subsequent_edits_second_guardrail_and_org_config_save_preserve_secrets(
        self, auth_client, viewer_client, organization, gateway_requests, shape
    ):
        initial_guardrails = (
            {}
            if shape == "rules"
            else {
                "checks": {
                    "pii-detection": {
                        "enabled": True,
                        "action": "block",
                        "confidence_threshold": 0.8,
                        "config": {},
                    }
                }
            }
        )
        AgentccOrgConfig.no_workspace_objects.create(
            organization=organization,
            version=1,
            is_active=True,
            guardrails=initial_guardrails,
        )

        # Step 1: Save first vendor guardrail with api_key.
        first = auth_client.post(
            UPDATE_GUARDRAIL,
            {
                "name": "lakera-guard",
                "config": {
                    "enabled": True,
                    "action": "block",
                    "threshold": 0.8,
                    "config": {"provider": "lakera", "api_key": LAKERA_KEY},
                },
            },
            format="json",
        )
        assert first.status_code == 200, first.content

        # Step 2: Save second vendor guardrail with access_key and secret_key.
        second = auth_client.post(
            UPDATE_GUARDRAIL,
            {
                "name": "bedrock-guardrails",
                "config": {
                    "enabled": True,
                    "action": "block",
                    "threshold": 0.8,
                    "config": {
                        "provider": "bedrock_guardrails",
                        "guardrail_id": "gr-123",
                        "access_key": BEDROCK_ACCESS,
                        "secret_key": BEDROCK_SECRET,
                    },
                },
            },
            format="json",
        )
        assert second.status_code == 200, second.content

        pushed = _pushed_guardrails(gateway_requests)
        assert pushed["checks"]["lakera-guard"]["config"]["api_key"] == LAKERA_KEY
        bedrock_pushed = pushed["checks"]["bedrock-guardrails"]["config"]
        assert bedrock_pushed["access_key"] == BEDROCK_ACCESS
        assert bedrock_pushed["secret_key"] == BEDROCK_SECRET

        # Step 3: Re-edit lakera-guard echoing sentinel without _policy.
        edit_resp = auth_client.post(
            UPDATE_GUARDRAIL,
            {
                "name": "lakera-guard",
                "config": {
                    "enabled": True,
                    "action": "warn",
                    "threshold": 0.5,
                    "config": {
                        "provider": "lakera",
                        "api_key": ENCRYPTED_SENTINEL,
                    },
                },
            },
            format="json",
        )
        assert edit_resp.status_code == 200, edit_resp.content

        edited_checks = _pushed_guardrails(gateway_requests)["checks"]
        assert edited_checks["lakera-guard"]["action"] == "warn"
        assert edited_checks["lakera-guard"]["config"]["api_key"] == LAKERA_KEY

        # Step 4: Save read-back org config via POST /agentcc/org-configs/.
        read_back = auth_client.get(ACTIVE).json()["result"]
        org_save = auth_client.post(
            ORG_CONFIGS,
            {
                "guardrails": read_back["guardrails"],
                "routing": {"strategy": "round_robin"},
            },
            format="json",
        )
        assert org_save.status_code == 200, org_save.content

        saved_checks = _pushed_guardrails(gateway_requests)["checks"]
        assert saved_checks["lakera-guard"]["config"]["api_key"] == LAKERA_KEY
        bedrock_after_save = saved_checks["bedrock-guardrails"]["config"]
        assert bedrock_after_save["access_key"] == BEDROCK_ACCESS
        assert bedrock_after_save["secret_key"] == BEDROCK_SECRET

        _assert_viewer_reads_hide_secrets(
            viewer_client,
            _active(organization),
            None,
            [LAKERA_KEY, BEDROCK_ACCESS, BEDROCK_SECRET],
        )

    def test_partial_rotation_from_named_policy_preserves_untouched_sibling_key(
        self, auth_client, viewer_client, organization, gateway_requests
    ):
        named_policy = AgentccGuardrailPolicy.no_workspace_objects.create(
            organization=organization,
            name="corp-bedrock",
            scope=AgentccGuardrailPolicy.SCOPE_GLOBAL,
            checks=[
                {
                    "name": "bedrock-guardrails",
                    "enabled": True,
                    "action": "block",
                    "config": {
                        "provider": "bedrock_guardrails",
                        "guardrail_id": "gr-1",
                        "access_key": ENCRYPTED_SENTINEL,
                        "secret_key": ENCRYPTED_SENTINEL,
                    },
                }
            ],
            encrypted_check_configs=CredentialManager.encrypt(
                {
                    "bedrock-guardrails": {
                        "access_key": BEDROCK_ACCESS,
                        "secret_key": BEDROCK_SECRET,
                    }
                }
            ),
        )
        v1 = AgentccOrgConfig.no_workspace_objects.create(
            organization=organization,
            version=1,
            is_active=True,
            guardrails={
                "checks": {
                    "bedrock-guardrails": {
                        "enabled": True,
                        "action": "block",
                        "confidence_threshold": 0.8,
                        "config": {
                            "provider": "bedrock_guardrails",
                            "guardrail_id": "gr-1",
                            "access_key": ENCRYPTED_SENTINEL,
                            "secret_key": ENCRYPTED_SENTINEL,
                        },
                        "_policy": str(named_policy.id),
                        "_policy_name": named_policy.name,
                        "_mode": named_policy.mode,
                        "_scope": named_policy.scope,
                    }
                }
            },
        )

        response = auth_client.post(
            UPDATE_GUARDRAIL,
            {
                "name": "bedrock-guardrails",
                "config": {
                    "enabled": True,
                    "action": "block",
                    "config": {
                        "provider": "bedrock_guardrails",
                        "guardrail_id": "gr-1",
                        "access_key": ENCRYPTED_SENTINEL,
                        "secret_key": BEDROCK_NEW_SECRET,
                    },
                },
            },
            format="json",
        )

        assert response.status_code == 200, response.content
        active = _active(organization)
        ui_policy = _ui_policy(organization)
        stored = active.guardrails["checks"]["bedrock-guardrails"]
        assert stored["_policy"] == str(ui_policy.id)
        assert "_policy_name" not in stored
        assert stored["config"]["access_key"] == ENCRYPTED_SENTINEL
        assert stored["config"]["secret_key"] == ENCRYPTED_SENTINEL

        pushed = _pushed_guardrails(gateway_requests)
        pushed_cfg = pushed["checks"]["bedrock-guardrails"]["config"]
        assert pushed_cfg["access_key"] == BEDROCK_ACCESS
        assert pushed_cfg["secret_key"] == BEDROCK_NEW_SECRET

        _assert_viewer_reads_hide_secrets(
            viewer_client,
            active,
            v1,
            [BEDROCK_ACCESS, BEDROCK_SECRET, BEDROCK_NEW_SECRET],
        )

    def test_forged_policy_reference_on_rules_is_stripped(
        self, auth_client, organization, gateway_requests
    ):
        foreign_org = Organization.objects.create(name="Foreign Guardrail Org")
        foreign_policy = AgentccGuardrailPolicy.no_workspace_objects.create(
            organization=foreign_org,
            name="foreign-lakera",
            checks=[
                {
                    "name": "lakera-guard",
                    "config": {"api_key": ENCRYPTED_SENTINEL},
                }
            ],
            encrypted_check_configs=CredentialManager.encrypt(
                {"lakera-guard": {"api_key": OTHER_SECRET}}
            ),
        )
        same_org_policy = AgentccGuardrailPolicy.no_workspace_objects.create(
            organization=organization,
            name="unlinked-lakera",
            checks=[
                {
                    "name": "lakera-guard",
                    "config": {"api_key": ENCRYPTED_SENTINEL},
                }
            ],
            encrypted_check_configs=CredentialManager.encrypt(
                {"lakera-guard": {"api_key": OTHER_SECRET}}
            ),
        )
        AgentccOrgConfig.no_workspace_objects.create(
            organization=organization, version=1, is_active=True, guardrails={}
        )

        for forged_policy in (foreign_policy, same_org_policy):
            response = auth_client.post(
                UPDATE_GUARDRAIL,
                {
                    "name": "lakera-guard",
                    "config": {
                        "enabled": True,
                        "action": "block",
                        "_policy": str(forged_policy.id),
                        "config": {
                            "provider": "lakera",
                            "api_key": ENCRYPTED_SENTINEL,
                        },
                    },
                },
                format="json",
            )
            assert response.status_code == 200, response.content
            rule = _active(organization).guardrails["rules"][0]
            assert "_policy" not in rule
            pushed = _pushed_guardrails(gateway_requests)
            assert OTHER_SECRET not in json.dumps(pushed)

    def test_failed_save_rolls_back_ui_guardrails_policy_without_leaking_secret(
        self, auth_client, organization, gateway_requests
    ):
        AgentccOrgConfig.no_workspace_objects.create(
            organization=organization, version=1, is_active=True, guardrails={}
        )

        # Validation failure (missing eval_ids on futureagi-eval) rolls back.
        invalid_resp = auth_client.post(
            UPDATE_GUARDRAIL,
            {
                "name": "futureagi-eval",
                "config": {
                    "enabled": True,
                    "action": "block",
                    "config": {"provider": "futureagi", "api_key": FI_KEY},
                },
            },
            format="json",
        )
        assert invalid_resp.status_code == 400
        assert FI_KEY not in invalid_resp.content.decode()
        assert not AgentccGuardrailPolicy.no_workspace_objects.filter(
            organization=organization, name="__ui_guardrails__", deleted=False
        ).exists()

        # Database write failure also rolls back __ui_guardrails__.
        with patch.object(
            AgentccOrgConfig,
            "save",
            side_effect=DataError(f"boom {LAKERA_KEY}"),
        ):
            db_resp = auth_client.post(
                UPDATE_GUARDRAIL,
                {
                    "name": "lakera-guard",
                    "config": {
                        "enabled": True,
                        "action": "block",
                        "config": {"provider": "lakera", "api_key": LAKERA_KEY},
                    },
                },
                format="json",
            )

        assert db_resp.status_code == 400
        assert LAKERA_KEY not in db_resp.content.decode()
        assert not AgentccGuardrailPolicy.no_workspace_objects.filter(
            organization=organization, name="__ui_guardrails__", deleted=False
        ).exists()
        assert _active(organization).version == 1
