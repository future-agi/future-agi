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
from agentcc.services.outbound_settings import ENCRYPTED_SENTINEL, SENSITIVE_KEYS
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
        decrypted = CredentialManager.decrypt(bytes(policy.encrypted_check_configs))
        assert decrypted["lakera-guard"]["api_key"] == SYNTHETIC_SECRET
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
        assert already_active_resp.json()["result"]["guardrails"]["rules"][0][
            "config"
        ] == [["api_key", ENCRYPTED_SENTINEL], ["project_id", "proj-keep"]]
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


KEY_POLICY_SECRET = "synthetic-key-policy-key-9044"


def _result(response):
    body = response.json()
    return body.get("result", body)


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.django_db
class TestMaskedReadRoundTripKeepsSecrets:
    """A read sent back as a save keeps every secret it showed as the placeholder."""

    def test_policy_get_then_put_keeps_secrets_and_unmasked_values(
        self, user, organization, workspace
    ):
        config = {
            "api_key": SYNTHETIC_SECRET,
            "project_id": "proj-keep",
            "client_secret": "synthetic-client-secret",
            "detect_secrets": True,
            "token_limit": 512,
            "headers": {"Authorization": "Bearer synthetic-header", "X-Trace": "t"},
        }
        client = _jwt_client(user, organization, workspace)
        with patch(
            "agentcc.views.guardrail_policy.sync_guardrail_policies", return_value=False
        ):
            created = client.post(
                POLICIES_URL,
                {
                    "name": "round-trip-policy",
                    "scope": AgentccGuardrailPolicy.SCOPE_GLOBAL,
                    "is_active": False,
                    "checks": [
                        {
                            "name": "lakera-guard",
                            "enabled": True,
                            "action": "block",
                            "config": copy.deepcopy(config),
                        }
                    ],
                },
                format="json",
            )
            assert created.status_code in (200, 201), created.content
            policy = AgentccGuardrailPolicy.no_workspace_objects.get(
                organization=organization, name="round-trip-policy"
            )
            read = client.get(f"{POLICIES_URL}{policy.id}/")
            assert read.status_code == status.HTTP_200_OK, read.content
            read_checks = _result(read)["checks"]
            # Secret-named text reads as the placeholder at any depth; flags
            # and numbers read as stored.
            assert read_checks[0]["config"] == {
                **config,
                "api_key": ENCRYPTED_SENTINEL,
                "client_secret": ENCRYPTED_SENTINEL,
                "headers": {
                    "Authorization": ENCRYPTED_SENTINEL,
                    "X-Trace": ENCRYPTED_SENTINEL,
                },
            }
            for secret in ("synthetic-client-secret", "synthetic-header"):
                assert secret not in read.content.decode()
            saved = client.patch(
                f"{POLICIES_URL}{policy.id}/",
                {"checks": read_checks},
                format="json",
            )
        assert saved.status_code == status.HTTP_200_OK, saved.content
        policy.refresh_from_db()
        assert policy.checks[0]["config"] == {
            **config,
            "api_key": ENCRYPTED_SENTINEL,
            "client_secret": ENCRYPTED_SENTINEL,
            "headers": {"Authorization": ENCRYPTED_SENTINEL, "X-Trace": "t"},
        }
        decrypted = CredentialManager.decrypt(bytes(policy.encrypted_check_configs))
        assert decrypted["lakera-guard"]["api_key"] == SYNTHETIC_SECRET
        assert decrypted["lakera-guard"]["client_secret"] == "synthetic-client-secret"
        # A flag is never a credential, so it is neither masked nor encrypted.
        assert "detect_secrets" not in decrypted["lakera-guard"]
        assert (
            decrypted["lakera-guard"]["headers.Authorization"]
            == "Bearer synthetic-header"
        )

    def test_policy_put_keeps_legacy_plaintext_secret(
        self, user, organization, workspace
    ):
        policy = AgentccGuardrailPolicy.no_workspace_objects.create(
            organization=organization,
            name="legacy-plaintext-policy",
            scope=AgentccGuardrailPolicy.SCOPE_GLOBAL,
            is_active=False,
            checks=[
                {
                    "name": "lakera-guard",
                    "enabled": True,
                    "action": "block",
                    "config": {"api_key": SYNTHETIC_SECRET, "project_id": "p"},
                }
            ],
        )
        client = _jwt_client(user, organization, workspace)
        with patch(
            "agentcc.views.guardrail_policy.sync_guardrail_policies", return_value=False
        ):
            read = client.get(f"{POLICIES_URL}{policy.id}/")
            assert SYNTHETIC_SECRET not in read.content.decode()
            saved = client.patch(
                f"{POLICIES_URL}{policy.id}/",
                {"checks": _result(read)["checks"]},
                format="json",
            )
        assert saved.status_code == status.HTTP_200_OK, saved.content
        policy.refresh_from_db()
        assert policy.checks[0]["config"]["api_key"] == ENCRYPTED_SENTINEL
        decrypted = CredentialManager.decrypt(bytes(policy.encrypted_check_configs))
        assert decrypted["lakera-guard"]["api_key"] == SYNTHETIC_SECRET

    def _save_and_read_back(self, client):
        guardrails = {
            "checks": {
                "lakera-guard": {
                    "enabled": True,
                    "action": "block",
                    "config": {"api_key": SYNTHETIC_SECRET, "project_id": "p"},
                }
            },
            "key_policies": [
                {
                    "id": "kp-1",
                    "key_ids": ["gw-key-1"],
                    "checks": {
                        "lakera-guard": {
                            "enabled": True,
                            "action": "block",
                            "config": {
                                "api_key": KEY_POLICY_SECRET,
                                "headers": {"Authorization": "Bearer synthetic-kp"},
                            },
                        }
                    },
                }
            ],
        }
        first = client.post(ORG_CONFIGS_URL, {"guardrails": guardrails}, format="json")
        assert first.status_code == status.HTTP_200_OK, first.content
        read = client.get(f"{ORG_CONFIGS_URL}active/")
        assert read.status_code == status.HTTP_200_OK, read.content
        rendered = read.content.decode()
        for secret in (SYNTHETIC_SECRET, KEY_POLICY_SECRET, "synthetic-kp"):
            assert secret not in rendered
        return _result(read)["guardrails"]

    def _assert_secrets_kept(self, organization):
        saved = AgentccOrgConfig.no_workspace_objects.get(
            organization=organization, is_active=True
        )
        assert saved.version == 2
        assert saved.guardrails["key_policies"][0]["checks"]["lakera-guard"][
            "config"
        ] == {
            "api_key": KEY_POLICY_SECRET,
            "headers": {"Authorization": "Bearer synthetic-kp"},
        }
        pushed = _build_payload(str(organization.id), saved)
        assert (
            pushed["guardrails"]["checks"]["lakera-guard"]["config"]["api_key"]
            == SYNTHETIC_SECRET
        )
        assert ENCRYPTED_SENTINEL not in json.dumps(pushed["guardrails"])

    def test_org_config_get_then_save_keeps_key_policy_secrets(
        self, user, organization, workspace
    ):
        AgentccAPIKey.no_workspace_objects.create(
            organization=organization, gateway_key_id="gw-key-1", name="Synthetic"
        )
        client = _jwt_client(user, organization, workspace)
        with patch("agentcc.services.config_push.get_gateway_client"):
            read_guardrails = self._save_and_read_back(client)
            resaved = client.post(
                ORG_CONFIGS_URL, {"guardrails": read_guardrails}, format="json"
            )
        assert resaved.status_code == status.HTTP_200_OK, resaved.content
        self._assert_secrets_kept(organization)

    def test_gateway_update_config_keeps_key_policy_secrets(
        self, user, organization, workspace
    ):
        AgentccAPIKey.no_workspace_objects.create(
            organization=organization, gateway_key_id="gw-key-1", name="Synthetic"
        )
        client = _jwt_client(user, organization, workspace)
        with patch("agentcc.services.config_push.get_gateway_client"):
            read_guardrails = self._save_and_read_back(client)
            resaved = client.post(
                f"{GATEWAY_URL}/update-config/",
                {"guardrails": read_guardrails},
                format="json",
            )
        assert resaved.status_code == status.HTTP_200_OK, resaved.content
        self._assert_secrets_kept(organization)

    def test_org_config_refuses_placeholder_with_nothing_stored(
        self, user, organization, workspace
    ):
        AgentccAPIKey.no_workspace_objects.create(
            organization=organization, gateway_key_id="gw-key-1", name="Synthetic"
        )
        _active_config(organization, version=1, is_active=True)
        client = _jwt_client(user, organization, workspace)
        with patch("agentcc.services.config_push.get_gateway_client") as gw_client:
            response = client.post(
                ORG_CONFIGS_URL,
                {
                    "guardrails": {
                        "checks": {},
                        "key_policies": [
                            {
                                "id": "kp-1",
                                "key_ids": ["gw-key-1"],
                                "checks": {
                                    "lakera-guard": {
                                        "enabled": True,
                                        "action": "block",
                                        "config": {"api_key": ENCRYPTED_SENTINEL},
                                    }
                                },
                            }
                        ],
                    }
                },
                format="json",
            )
        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
        assert "no saved value exists to keep" in response.content.decode()
        assert (
            AgentccOrgConfig.no_workspace_objects.filter(
                organization=organization
            ).count()
            == 1
        )
        gw_client.return_value.set_org_config.assert_not_called()


def test_validation_blob_keys_match_the_serializer_blob_keys():
    """The keys a save restores from the blob are the keys a save encrypts."""
    from agentcc.guardrail_config_validation import _GUARDRAIL_BLOB_KEYS

    assert _GUARDRAIL_BLOB_KEYS == SENSITIVE_KEYS
