"""Guardrail check configs must be JSON objects across save, sync, read, and push.

Pairs-list configs (``[["api_key", "<value>"]]``) are rejected on every write path
(org configs, gateway update-config, gateway update-guardrail, and guardrail
policies including the org-config editor context and deferred builtins). Any
legacy pairs-list or unencrypted secret already present in storage is masked on
read, activate, and diff responses, and refused before gateway sync or push.
"""

import copy
import json
import uuid
from unittest.mock import MagicMock, patch

import pytest
from rest_framework import status

from accounts.tests.test_rbac_regressions import _jwt_client
from agentcc.models import AgentccAPIKey, AgentccOrgConfig
from agentcc.models.guardrail_policy import AgentccGuardrailPolicy
from agentcc.serializers.guardrail_policy import (
    _ORG_CONFIG_EDITOR_CONTEXT,
    AgentccGuardrailPolicySerializer,
)
from agentcc.services.config_push import (
    OrgConfigRejected,
    _build_payload,
    _transform_guardrails,
    push_org_config,
    validate_org_config,
)
from agentcc.services.guardrail_sync import sync_guardrail_policies
from agentcc.services.outbound_settings import ENCRYPTED_SENTINEL
from integrations.services.credentials import CredentialManager

ORG_CONFIGS_URL = "/agentcc/org-configs/"
POLICIES_URL = "/agentcc/guardrail-policies/"
GATEWAY_URL = "/agentcc/gateways/default"

SYNTHETIC_SECRET = "synthetic-pairs-list-key-9041"
PAIRS_CONFIG = [["api_key", SYNTHETIC_SECRET], ["project_id", "proj-keep"]]


def _key(organization):
    return AgentccAPIKey.no_workspace_objects.create(
        organization=organization,
        gateway_key_id=f"gateway-{uuid.uuid4()}",
        name="Synthetic",
    )


def _active_config(organization, guardrails=None, *, version=1, is_active=True):
    return AgentccOrgConfig.no_workspace_objects.create(
        organization=organization,
        version=version,
        is_active=is_active,
        guardrails={"checks": {}} if guardrails is None else guardrails,
    )


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.django_db
class TestGuardrailPairsListRejectedOnEveryWritePath:
    @pytest.mark.parametrize(
        "guardrails",
        [
            pytest.param(
                {
                    "checks": {
                        "lakera-guard": {
                            "enabled": True,
                            "action": "block",
                            "config": PAIRS_CONFIG,
                        }
                    }
                },
                id="checks-dict",
            ),
            pytest.param(
                {
                    "checks": [
                        {
                            "name": "lakera-guard",
                            "enabled": True,
                            "action": "block",
                            "config": PAIRS_CONFIG,
                        }
                    ]
                },
                id="checks-list",
            ),
            pytest.param(
                {
                    "rules": [
                        {
                            "name": "lakera-guard",
                            "enabled": True,
                            "action": "block",
                            "config": PAIRS_CONFIG,
                        }
                    ]
                },
                id="rules-list",
            ),
            pytest.param(
                {
                    "checks": {
                        "pii-detection": {
                            "enabled": True,
                            "action": "block",
                            "config": {},
                        }
                    },
                    "rules": [
                        {
                            "name": "lakera-guard",
                            "enabled": True,
                            "action": "block",
                            "config": PAIRS_CONFIG,
                        }
                    ],
                },
                id="unselected-rules-sibling",
            ),
            pytest.param(
                {
                    "checks": {},
                    "key_policies": [
                        {
                            "id": "kp-1",
                            "key_ids": ["gw-key-1"],
                            "checks": {
                                "lakera-guard": {
                                    "enabled": True,
                                    "action": "block",
                                    "config": PAIRS_CONFIG,
                                }
                            },
                        }
                    ],
                },
                id="inline-key-policy",
            ),
        ],
    )
    def test_org_config_create_rejects_pairs_list_without_storing_or_pushing(
        self, user, organization, workspace, guardrails
    ):
        client = _jwt_client(user, organization, workspace)
        with patch("agentcc.services.config_push.get_gateway_client") as gw_client:
            response = client.post(
                ORG_CONFIGS_URL,
                {"guardrails": guardrails},
                format="json",
            )

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
        body = response.content.decode()
        assert "must be a JSON object." in body
        assert SYNTHETIC_SECRET not in body
        assert not AgentccOrgConfig.no_workspace_objects.filter(
            organization=organization
        ).exists()
        assert not AgentccGuardrailPolicy.no_workspace_objects.filter(
            organization=organization
        ).exists()
        gw_client.return_value.set_org_config.assert_not_called()

    @pytest.mark.parametrize(
        "guardrails_patch",
        [
            pytest.param(
                {
                    "checks": {
                        "lakera-guard": {
                            "enabled": True,
                            "action": "block",
                            "config": PAIRS_CONFIG,
                        }
                    }
                },
                id="checks-dict",
            ),
            pytest.param(
                {
                    "rules": [
                        {
                            "name": "lakera-guard",
                            "enabled": True,
                            "action": "block",
                            "config": PAIRS_CONFIG,
                        }
                    ]
                },
                id="rules-list",
            ),
            pytest.param(
                {
                    "checks": {
                        "pii-detection": {
                            "enabled": True,
                            "action": "block",
                            "config": {},
                        }
                    },
                    "rules": [
                        {
                            "name": "lakera-guard",
                            "enabled": True,
                            "action": "block",
                            "config": PAIRS_CONFIG,
                        }
                    ],
                },
                id="unselected-rules-sibling",
            ),
        ],
    )
    def test_gateway_update_config_rejects_pairs_list_patch(
        self, user, organization, workspace, guardrails_patch
    ):
        _active_config(organization, version=1, is_active=True)
        client = _jwt_client(user, organization, workspace)

        with patch("agentcc.services.config_push.get_gateway_client") as gw_client:
            response = client.post(
                f"{GATEWAY_URL}/update-config/",
                {"guardrails": guardrails_patch},
                format="json",
            )

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
        body = response.content.decode()
        assert "must be a JSON object." in body
        assert SYNTHETIC_SECRET not in body
        assert (
            AgentccOrgConfig.no_workspace_objects.filter(
                organization=organization
            ).count()
            == 1
        )
        gw_client.return_value.set_org_config.assert_not_called()

    def test_gateway_update_guardrail_rejects_pairs_list_config(
        self, user, organization, workspace
    ):
        _active_config(organization, version=1, is_active=True)
        client = _jwt_client(user, organization, workspace)

        with patch("agentcc.services.config_push.get_gateway_client") as gw_client:
            response = client.post(
                f"{GATEWAY_URL}/update-guardrail/",
                {
                    "name": "lakera-guard",
                    "config": {
                        "enabled": True,
                        "action": "block",
                        "config": PAIRS_CONFIG,
                    },
                },
                format="json",
            )

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
        body = response.content.decode()
        assert "config.config must be a JSON object." in body
        assert SYNTHETIC_SECRET not in body
        assert (
            AgentccOrgConfig.no_workspace_objects.filter(
                organization=organization
            ).count()
            == 1
        )
        gw_client.return_value.set_org_config.assert_not_called()

    def test_guardrail_policy_api_and_editor_context_reject_pairs_list_configs(
        self, user, organization, workspace
    ):
        client = _jwt_client(user, organization, workspace)
        api_key = _key(organization)

        with patch(
            "agentcc.views.guardrail_policy.sync_guardrail_policies", return_value=False
        ):
            custom_resp = client.post(
                POLICIES_URL,
                {
                    "name": "pairs-custom-policy",
                    "scope": AgentccGuardrailPolicy.SCOPE_GLOBAL,
                    "is_active": False,
                    "checks": [
                        {
                            "name": "lakera-guard",
                            "enabled": True,
                            "action": "block",
                            "config": PAIRS_CONFIG,
                        }
                    ],
                },
                format="json",
            )
            keyword_resp = client.post(
                POLICIES_URL,
                {
                    "name": "pairs-keyword-policy",
                    "scope": AgentccGuardrailPolicy.SCOPE_GLOBAL,
                    "is_active": False,
                    "checks": [
                        {
                            "name": "keyword-blocklist",
                            "enabled": False,
                            "action": "block",
                            "config": PAIRS_CONFIG,
                        }
                    ],
                },
                format="json",
            )
            key_builtin_resp = client.post(
                POLICIES_URL,
                {
                    "name": "pairs-key-builtin-policy",
                    "scope": AgentccGuardrailPolicy.SCOPE_KEY,
                    "applied_keys": [str(api_key.id)],
                    "is_active": False,
                    "checks": [
                        {
                            "name": "pii-detection",
                            "enabled": False,
                            "action": "block",
                            "config": PAIRS_CONFIG,
                        }
                    ],
                },
                format="json",
            )

        for resp in (custom_resp, keyword_resp, key_builtin_resp):
            assert resp.status_code == status.HTTP_400_BAD_REQUEST, resp.content
            body = resp.content.decode()
            assert "invalid config" in body
            assert SYNTHETIC_SECRET not in body

        editor_policy = AgentccGuardrailPolicy.no_workspace_objects.create(
            organization=organization,
            name="__ui_guardrails__",
            scope=AgentccGuardrailPolicy.SCOPE_GLOBAL,
            is_active=True,
            checks=[],
        )
        editor_serializer = AgentccGuardrailPolicySerializer(
            editor_policy,
            data={
                "checks": [
                    {
                        "name": "lakera-guard",
                        "enabled": True,
                        "action": "block",
                        "config": PAIRS_CONFIG,
                    }
                ]
            },
            partial=True,
            context={"org_config_editor": _ORG_CONFIG_EDITOR_CONTEXT},
        )
        assert not editor_serializer.is_valid()
        assert "checks" in editor_serializer.errors

    def test_object_config_secret_is_encrypted_on_save_and_injected_on_push(
        self, user, organization, workspace
    ):
        client = _jwt_client(user, organization, workspace)
        gw = MagicMock()

        with patch("agentcc.services.config_push.get_gateway_client", return_value=gw):
            response = client.post(
                ORG_CONFIGS_URL,
                {
                    "guardrails": {
                        "checks": {
                            "lakera-guard": {
                                "enabled": True,
                                "action": "block",
                                "config": {
                                    "api_key": SYNTHETIC_SECRET,
                                    "project_id": "proj-keep",
                                },
                            }
                        }
                    }
                },
                format="json",
            )

        assert response.status_code == status.HTTP_200_OK, response.content
        assert SYNTHETIC_SECRET not in response.content.decode()
        saved = AgentccOrgConfig.no_workspace_objects.get(
            organization=organization, is_active=True
        )
        assert (
            saved.guardrails["checks"]["lakera-guard"]["config"]["api_key"]
            == ENCRYPTED_SENTINEL
        )
        policy = AgentccGuardrailPolicy.no_workspace_objects.get(
            organization=organization, name="__ui_guardrails__"
        )
        assert CredentialManager.decrypt(bytes(policy.encrypted_check_configs)) == {
            "lakera-guard": {"api_key": SYNTHETIC_SECRET}
        }
        pushed = _build_payload(str(organization.id), saved)
        assert (
            pushed["guardrails"]["checks"]["lakera-guard"]["config"]["api_key"]
            == SYNTHETIC_SECRET
        )


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.django_db
class TestLegacyPairsListNeverEchoedOrPushed:
    def test_org_config_reads_diff_activate_and_policy_reads_mask_pairs_list_secrets(
        self, user, organization, workspace
    ):
        legacy_guardrails = {
            "checks": {
                "pii-detection": {"enabled": True, "action": "block", "config": {}}
            },
            "rules": [
                {
                    "name": "lakera-guard",
                    "enabled": True,
                    "action": "block",
                    "config": copy.deepcopy(PAIRS_CONFIG),
                }
            ],
        }
        v1 = _active_config(
            organization,
            guardrails={"checks": {}},
            version=1,
            is_active=False,
        )
        v2 = _active_config(
            organization,
            guardrails=copy.deepcopy(legacy_guardrails),
            version=2,
            is_active=True,
        )
        v3_inactive = _active_config(
            organization,
            guardrails={
                "rules": [
                    {
                        "name": "lakera-guard",
                        "enabled": True,
                        "action": "block",
                        "config": copy.deepcopy(PAIRS_CONFIG),
                    }
                ]
            },
            version=3,
            is_active=False,
        )
        legacy_policy = AgentccGuardrailPolicy.no_workspace_objects.create(
            organization=organization,
            name="legacy-pairs-policy",
            scope=AgentccGuardrailPolicy.SCOPE_GLOBAL,
            is_active=True,
            checks=[
                {
                    "name": "lakera-guard",
                    "enabled": True,
                    "action": "block",
                    "config": copy.deepcopy(PAIRS_CONFIG),
                }
            ],
        )

        client = _jwt_client(user, organization, workspace)
        gw = MagicMock()
        with patch("agentcc.views.gateway.get_gateway_client", return_value=gw):
            list_resp = client.get(ORG_CONFIGS_URL)
            detail_resp = client.get(f"{ORG_CONFIGS_URL}{v2.id}/")
            active_resp = client.get(f"{ORG_CONFIGS_URL}active/")
            gateway_resp = client.get(f"{GATEWAY_URL}/config/")
            diff_resp = client.get(
                f"{ORG_CONFIGS_URL}{v2.id}/diff/", {"compare_to": str(v1.id)}
            )
            already_active_resp = client.post(f"{ORG_CONFIGS_URL}{v2.id}/activate/")
            activate_bad_resp = client.post(
                f"{ORG_CONFIGS_URL}{v3_inactive.id}/activate/"
            )
            policy_list_resp = client.get(POLICIES_URL)
            policy_detail_resp = client.get(f"{POLICIES_URL}{legacy_policy.id}/")

        for resp in (
            list_resp,
            detail_resp,
            active_resp,
            gateway_resp,
            diff_resp,
            already_active_resp,
            policy_list_resp,
            policy_detail_resp,
        ):
            assert resp.status_code == status.HTTP_200_OK, resp.content
            rendered = resp.content.decode()
            assert SYNTHETIC_SECRET not in rendered
            assert ENCRYPTED_SENTINEL in rendered

        active_rules = active_resp.json()["result"]["guardrails"]["rules"]
        assert active_rules[0]["config"] == [
            ["api_key", ENCRYPTED_SENTINEL],
            ["project_id", "proj-keep"],
        ]
        assert (
            already_active_resp.json()["result"]["guardrails"]["rules"][0]["config"]
            == [["api_key", ENCRYPTED_SENTINEL], ["project_id", "proj-keep"]]
        )
        assert activate_bad_resp.status_code == status.HTTP_400_BAD_REQUEST
        assert SYNTHETIC_SECRET not in activate_bad_resp.content.decode()
        v2.refresh_from_db()
        v3_inactive.refresh_from_db()
        assert v2.is_active is True
        assert v3_inactive.is_active is False
        assert v2.guardrails == legacy_guardrails

    @pytest.mark.parametrize(
        "guardrails",
        [
            pytest.param(
                {
                    "checks": [
                        {
                            "name": "lakera-guard",
                            "enabled": True,
                            "action": "block",
                            "config": copy.deepcopy(PAIRS_CONFIG),
                        }
                    ]
                },
                id="checks-list",
            ),
            pytest.param(
                {
                    "rules": [
                        {
                            "name": "lakera-guard",
                            "enabled": True,
                            "action": "block",
                            "config": copy.deepcopy(PAIRS_CONFIG),
                        }
                    ]
                },
                id="rules-list",
            ),
        ],
    )
    def test_transform_and_push_refuse_legacy_pairs_list_without_delivery(
        self, organization, guardrails
    ):
        legacy = _active_config(organization, guardrails=guardrails)

        with pytest.raises(OrgConfigRejected) as raised:
            _transform_guardrails(guardrails, org_id=str(organization.id))
        assert SYNTHETIC_SECRET not in str(raised.value)

        with pytest.raises(OrgConfigRejected):
            validate_org_config(legacy)

        with patch("agentcc.services.config_push.get_gateway_client") as gw_client:
            assert push_org_config(str(organization.id), legacy) is False
            gw_client.return_value.set_org_config.assert_not_called()

    def test_validate_org_config_refuses_unselected_rules_pairs_list_sibling(
        self, organization
    ):
        legacy = _active_config(
            organization,
            guardrails={
                "checks": {
                    "pii-detection": {"enabled": True, "action": "block", "config": {}}
                },
                "rules": [
                    {
                        "name": "lakera-guard",
                        "enabled": True,
                        "action": "block",
                        "config": copy.deepcopy(PAIRS_CONFIG),
                    }
                ],
            },
        )

        with pytest.raises(OrgConfigRejected) as raised:
            validate_org_config(legacy)
        assert SYNTHETIC_SECRET not in str(raised.value)
        assert "guardrails.rules[0].config" in str(raised.value)

    @pytest.mark.parametrize("push", [False, True])
    def test_guardrail_sync_refuses_legacy_policy_pairs_list_config(
        self, organization, push
    ):
        active = _active_config(organization, guardrails={"checks": {}})
        AgentccGuardrailPolicy.no_workspace_objects.create(
            organization=organization,
            name="legacy-sync-pairs-policy",
            scope=AgentccGuardrailPolicy.SCOPE_GLOBAL,
            is_active=True,
            checks=[
                {
                    "name": "lakera-guard",
                    "enabled": True,
                    "action": "block",
                    "config": copy.deepcopy(PAIRS_CONFIG),
                }
            ],
        )

        with patch("agentcc.services.config_push.get_gateway_client") as gw_client:
            with pytest.raises(OrgConfigRejected) as raised:
                sync_guardrail_policies(organization, push=push)

        assert SYNTHETIC_SECRET not in str(raised.value)
        active.refresh_from_db()
        assert active.guardrails == {"checks": {}}
        assert SYNTHETIC_SECRET not in json.dumps(active.guardrails)
        gw_client.return_value.set_org_config.assert_not_called()
