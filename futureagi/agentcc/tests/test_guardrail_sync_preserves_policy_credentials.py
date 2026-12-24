"""Regression tests ensuring org-config saves and policy sync preserve checks."""

import json
from unittest.mock import patch

import pytest
from cryptography.fernet import Fernet
from rest_framework import status

from agentcc.models import AgentccGuardrailPolicy, AgentccOrgConfig
from agentcc.services.config_push import _build_payload
from agentcc.services.guardrail_sync import (
    UI_GUARDRAILS_POLICY_NAME,
    sync_guardrail_policies,
)
from agentcc.services.outbound_settings import ENCRYPTED_SENTINEL
from integrations.services.credentials import CredentialManager

ALPHA_SECRET = "sk-alpha-lakera-secret"
OTHER_POLICY_SECRET = "sk-other-policy-aporia-secret"
UI_SECRET = "sk-ui-aporia-secret"
QUICK_SECRET = "sk-quick-editor-lakera"
UPDATE_CONFIG_SECRET = "sk-update-config-lakera"
LEGACY_SECRET = "sk-legacy-direct-lakera"
BEDROCK_ACCESS_OLD = "ak-bedrock-old"
BEDROCK_ACCESS_NEW = "ak-bedrock-rotated"
BEDROCK_SECRET = "sk-bedrock-kept"


@pytest.fixture(autouse=True)
def _encryption_key(settings):
    settings.INTEGRATION_ENCRYPTION_KEY = Fernet.generate_key().decode()


def _active_config(organization):
    return AgentccOrgConfig.no_workspace_objects.get(
        organization=organization, is_active=True, deleted=False
    )


def _create_global_policy(organization, name, checks, secrets=None, *, priority=100):
    return AgentccGuardrailPolicy.no_workspace_objects.create(
        organization=organization,
        name=name,
        scope=AgentccGuardrailPolicy.SCOPE_GLOBAL,
        mode=AgentccGuardrailPolicy.MODE_ENFORCE,
        is_active=True,
        priority=priority,
        checks=checks,
        encrypted_check_configs=(
            CredentialManager.encrypt(secrets) if secrets else None
        ),
    )


def _seed_active_config(organization, guardrails=None):
    return AgentccOrgConfig.no_workspace_objects.create(
        organization=organization,
        version=1,
        is_active=True,
        guardrails=guardrails if guardrails is not None else {},
    )


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize("keep_policy_ref", [True, False])
@patch("agentcc.services.config_push.get_gateway_client")
def test_org_config_save_preserves_other_policy_credentials_on_checks_dict(
    client, auth_client, organization, keep_policy_ref
):
    _seed_active_config(organization)
    alpha = _create_global_policy(
        organization,
        "Alpha",
        [
            {
                "name": "lakera-guard",
                "enabled": True,
                "action": "block",
                "threshold": 0.7,
                "config": {"provider": "lakera", "api_key": ENCRYPTED_SENTINEL},
            }
        ],
        {"lakera-guard": {"api_key": ALPHA_SECRET}},
    )
    assert sync_guardrail_policies(organization, push=False) is not False

    read_resp = auth_client.get("/agentcc/org-configs/active/")
    assert read_resp.status_code == status.HTTP_200_OK, read_resp.json()
    read_guardrails = read_resp.json()["result"]["guardrails"]
    read_lakera = dict(read_guardrails["checks"][0])
    read_lakera.pop("name")
    if not keep_policy_ref:
        for key in list(read_lakera):
            if key.startswith("_"):
                read_lakera.pop(key)

    save_resp = auth_client.post(
        "/agentcc/org-configs/",
        {
            "guardrails": {
                "fail_open": False,
                "pipeline_mode": "parallel",
                "checks": {
                    "lakera-guard": read_lakera,
                    "aporia-guard": {
                        "enabled": True,
                        "action": "warn",
                        "config": {"provider": "aporia", "api_key": UI_SECRET},
                    },
                },
            }
        },
        format="json",
    )
    assert save_resp.status_code == status.HTTP_200_OK, save_resp.json()
    assert UI_SECRET not in json.dumps(save_resp.json())
    assert ALPHA_SECRET not in json.dumps(save_resp.json())

    active = _active_config(organization)
    ui_policy = AgentccGuardrailPolicy.no_workspace_objects.get(
        organization=organization,
        name=UI_GUARDRAILS_POLICY_NAME,
        deleted=False,
    )
    assert active.guardrails["checks"]["lakera-guard"]["_policy"] == str(alpha.id)
    assert active.guardrails["checks"]["aporia-guard"]["_policy"] == str(ui_policy.id)
    assert [c["name"] for c in ui_policy.checks] == ["aporia-guard"]

    pushed = client.return_value.set_org_config.call_args.args[1]["guardrails"]
    assert pushed["checks"]["lakera-guard"]["config"]["api_key"] == ALPHA_SECRET
    assert pushed["checks"]["aporia-guard"]["config"]["api_key"] == UI_SECRET

    # Subsequent policy sync still keeps both policies' checks and credentials,
    # even though "Alpha" sorts before "__ui_guardrails__" in ASCII.
    synced = sync_guardrail_policies(organization, push=False)
    wire = _build_payload(str(organization.id), synced)["guardrails"]["checks"]
    assert wire["lakera-guard"]["config"]["api_key"] == ALPHA_SECRET
    assert wire["aporia-guard"]["config"]["api_key"] == UI_SECRET


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.parametrize("shape", ["checks-list", "rules"])
@patch("agentcc.services.config_push.get_gateway_client")
def test_org_config_save_preserves_other_policy_refs_and_strips_forged_refs(
    client, auth_client, organization, shape
):
    alpha = _create_global_policy(
        organization,
        "Alpha",
        [
            {
                "name": "lakera-guard",
                "enabled": True,
                "action": "block",
                "config": {"provider": "lakera", "api_key": ENCRYPTED_SENTINEL},
            }
        ],
        {"lakera-guard": {"api_key": ALPHA_SECRET}},
    )
    other_policy = AgentccGuardrailPolicy.no_workspace_objects.create(
        organization=organization,
        name="Beta",
        scope=AgentccGuardrailPolicy.SCOPE_KEY,
        mode=AgentccGuardrailPolicy.MODE_ENFORCE,
        is_active=False,
        checks=[
            {
                "name": "aporia-guard",
                "enabled": True,
                "action": "warn",
                "config": {"provider": "aporia", "api_key": ENCRYPTED_SENTINEL},
            }
        ],
        encrypted_check_configs=CredentialManager.encrypt(
            {"aporia-guard": {"api_key": OTHER_POLICY_SECRET}}
        ),
    )
    stored_entry = {
        "name": "lakera-guard",
        "enabled": True,
        "action": "block",
        "config": {"provider": "lakera", "api_key": ENCRYPTED_SENTINEL},
        "_policy": str(alpha.id),
    }
    if shape == "checks-list":
        _seed_active_config(organization, {"checks": [stored_entry]})
    else:
        _seed_active_config(organization, {"rules": [stored_entry]})

    # Forged _policy paired with an unresolved sentinel on a check not in the
    # active config is rejected outright on list-shaped checks (rules are routed
    # through the policy serializer and strip the forged link without adopting
    # Beta's secret).
    forged_entries = [
        {
            "name": "lakera-guard",
            "enabled": True,
            "action": "block",
            "config": {"provider": "lakera", "api_key": ENCRYPTED_SENTINEL},
        },
        {
            "name": "aporia-guard",
            "enabled": True,
            "action": "warn",
            "config": {"provider": "aporia", "api_key": ENCRYPTED_SENTINEL},
            "_policy": str(other_policy.id),
        },
    ]
    forged_payload = (
        {"guardrails": {"checks": forged_entries}}
        if shape == "checks-list"
        else {"guardrails": {"rules": forged_entries}}
    )
    forged_resp = auth_client.post(
        "/agentcc/org-configs/", forged_payload, format="json"
    )
    if shape == "checks-list":
        assert forged_resp.status_code == status.HTTP_400_BAD_REQUEST, (
            forged_resp.json()
        )
        assert OTHER_POLICY_SECRET not in json.dumps(forged_resp.json())

    submitted_entries = [
        {
            "name": "lakera-guard",
            "enabled": True,
            "action": "block",
            "config": {"provider": "lakera", "api_key": ENCRYPTED_SENTINEL},
        },
        {
            "name": "aporia-guard",
            "enabled": False,
            "action": "warn",
            "config": {"provider": "aporia"},
            "_policy": str(other_policy.id),
        },
    ]
    payload = (
        {"guardrails": {"checks": submitted_entries}}
        if shape == "checks-list"
        else {"guardrails": {"rules": submitted_entries}}
    )
    resp = auth_client.post("/agentcc/org-configs/", payload, format="json")
    assert resp.status_code == status.HTTP_200_OK, resp.json()

    active = _active_config(organization)
    saved_entries = (
        active.guardrails["checks"]
        if shape == "checks-list"
        else active.guardrails["rules"]
    )
    by_name = {row["name"]: row for row in saved_entries}
    assert by_name["lakera-guard"]["_policy"] == str(alpha.id)
    assert by_name["aporia-guard"].get("_policy") != str(other_policy.id)

    pushed = client.return_value.set_org_config.call_args.args[1]["guardrails"]
    assert pushed["checks"]["lakera-guard"]["config"]["api_key"] == ALPHA_SECRET
    assert (
        pushed["checks"]["aporia-guard"]["config"].get("api_key") != OTHER_POLICY_SECRET
    )
    assert OTHER_POLICY_SECRET not in json.dumps(pushed)


@pytest.mark.integration
@pytest.mark.api
@patch("agentcc.services.config_push.get_gateway_client")
def test_org_config_save_rotating_one_secret_keeps_other_policy_sibling_secret(
    client, auth_client, organization
):
    _seed_active_config(organization)
    _create_global_policy(
        organization,
        "Alpha",
        [
            {
                "name": "bedrock-guardrails",
                "enabled": True,
                "action": "block",
                "config": {
                    "provider": "bedrock_guardrails",
                    "access_key": ENCRYPTED_SENTINEL,
                    "secret_key": ENCRYPTED_SENTINEL,
                },
            }
        ],
        {
            "bedrock-guardrails": {
                "access_key": BEDROCK_ACCESS_OLD,
                "secret_key": BEDROCK_SECRET,
            }
        },
    )
    assert sync_guardrail_policies(organization, push=False) is not False

    resp = auth_client.post(
        "/agentcc/org-configs/",
        {
            "guardrails": {
                "checks": {
                    "bedrock-guardrails": {
                        "enabled": True,
                        "action": "block",
                        "config": {
                            "provider": "bedrock_guardrails",
                            "access_key": BEDROCK_ACCESS_NEW,
                            "secret_key": ENCRYPTED_SENTINEL,
                        },
                    }
                }
            }
        },
        format="json",
    )
    assert resp.status_code == status.HTTP_200_OK, resp.json()
    active = _active_config(organization)
    assert BEDROCK_ACCESS_NEW not in json.dumps(active.guardrails)
    assert BEDROCK_SECRET not in json.dumps(active.guardrails)

    pushed = client.return_value.set_org_config.call_args.args[1]["guardrails"]
    bedrock_cfg = pushed["checks"]["bedrock-guardrails"]["config"]
    assert bedrock_cfg["access_key"] == BEDROCK_ACCESS_NEW
    assert bedrock_cfg["secret_key"] == BEDROCK_SECRET


@pytest.mark.integration
@pytest.mark.api
@patch("agentcc.services.config_push.get_gateway_client")
def test_global_policy_save_keeps_org_config_check_credentials_and_refuses_plaintext_update_guardrail(
    client, auth_client, organization
):
    _seed_active_config(organization)
    # Plaintext secrets are refused on update-guardrail (must use org-configs or policies).
    refused_resp = auth_client.post(
        "/agentcc/gateways/default/update-guardrail/",
        {
            "name": "lakera-guard",
            "config": {
                "enabled": True,
                "action": "block",
                "threshold": 0.6,
                "config": {"provider": "lakera", "api_key": QUICK_SECRET},
            },
        },
        format="json",
    )
    assert refused_resp.status_code == status.HTTP_400_BAD_REQUEST, refused_resp.json()

    save_resp = auth_client.post(
        "/agentcc/org-configs/",
        {
            "guardrails": {
                "checks": {
                    "lakera-guard": {
                        "enabled": True,
                        "action": "block",
                        "confidence_threshold": 0.6,
                        "config": {"provider": "lakera", "api_key": QUICK_SECRET},
                    }
                }
            }
        },
        format="json",
    )
    assert save_resp.status_code == status.HTTP_200_OK, save_resp.json()

    after_update = _active_config(organization)
    assert QUICK_SECRET not in json.dumps(after_update.guardrails)
    first_push = client.return_value.set_org_config.call_args.args[1]["guardrails"]
    assert first_push["checks"]["lakera-guard"]["config"]["api_key"] == QUICK_SECRET

    policy_resp = auth_client.post(
        "/agentcc/guardrail-policies/",
        {
            "name": "pii-policy",
            "scope": "global",
            "mode": "enforce",
            "checks": [{"name": "pii-detector", "action": "block"}],
        },
        format="json",
    )
    assert policy_resp.status_code == status.HTTP_200_OK, policy_resp.json()

    pushed = client.return_value.set_org_config.call_args.args[1]["guardrails"]
    assert "pii-detection" in pushed["checks"]
    assert pushed["checks"]["lakera-guard"]["config"]["api_key"] == QUICK_SECRET
    assert pushed["checks"]["lakera-guard"]["confidence_threshold"] == 0.6


@pytest.mark.integration
@pytest.mark.api
@patch("agentcc.services.config_push.get_gateway_client")
def test_global_policy_save_keeps_update_config_check_credentials(
    client, auth_client, organization
):
    _seed_active_config(organization)
    update_resp = auth_client.post(
        "/agentcc/gateways/default/update-config/",
        {
            "guardrails": {
                "checks": {
                    "lakera-guard": {
                        "enabled": True,
                        "action": "block",
                        "confidence_threshold": 0.55,
                        "config": {
                            "provider": "lakera",
                            "api_key": UPDATE_CONFIG_SECRET,
                        },
                    }
                }
            }
        },
        format="json",
    )
    assert update_resp.status_code == status.HTTP_200_OK, update_resp.json()
    assert UPDATE_CONFIG_SECRET not in json.dumps(
        _active_config(organization).guardrails
    )

    policy_resp = auth_client.post(
        "/agentcc/guardrail-policies/",
        {
            "name": "pii-policy",
            "scope": "global",
            "mode": "enforce",
            "checks": [{"name": "pii-detector", "action": "block"}],
        },
        format="json",
    )
    assert policy_resp.status_code == status.HTTP_200_OK, policy_resp.json()

    pushed = client.return_value.set_org_config.call_args.args[1]["guardrails"]
    assert "pii-detection" in pushed["checks"]
    assert pushed["checks"]["lakera-guard"]["config"]["api_key"] == UPDATE_CONFIG_SECRET
    assert pushed["checks"]["lakera-guard"]["confidence_threshold"] == 0.55


@pytest.mark.integration
def test_sync_preserves_legacy_unowned_credentialed_check_in_active_config(
    organization,
):
    _seed_active_config(
        organization,
        {
            "checks": {
                "lakera-guard": {
                    "enabled": True,
                    "action": "block",
                    "confidence_threshold": 0.65,
                    "config": {"provider": "lakera", "api_key": LEGACY_SECRET},
                }
            }
        },
    )
    _create_global_policy(
        organization,
        "pii-policy",
        [{"name": "pii-detector", "action": "block"}],
    )

    synced = sync_guardrail_policies(organization, push=False)
    wire = _build_payload(str(organization.id), synced)["guardrails"]["checks"]
    assert "pii-detection" in wire
    assert wire["lakera-guard"]["config"]["api_key"] == LEGACY_SECRET
    assert wire["lakera-guard"]["confidence_threshold"] == 0.65


@pytest.mark.integration
@pytest.mark.api
@patch("agentcc.services.config_push.get_gateway_client")
def test_policy_sync_keeps_blocking_check_enabled_via_update_guardrail(
    client, auth_client, organization
):
    _seed_active_config(organization)
    update_resp = auth_client.post(
        "/agentcc/gateways/default/update-guardrail/",
        {
            "name": "prompt-injection",
            "config": {
                "enabled": True,
                "action": "block",
                "threshold": 0.45,
                "config": {},
            },
        },
        format="json",
    )
    assert update_resp.status_code == status.HTTP_200_OK, update_resp.json()

    policy_resp = auth_client.post(
        "/agentcc/guardrail-policies/",
        {
            "name": "org-wide",
            "scope": "global",
            "mode": "enforce",
            "checks": [{"name": "pii-detector", "action": "block"}],
        },
        format="json",
    )
    assert policy_resp.status_code == status.HTTP_200_OK, policy_resp.json()

    pushed = client.return_value.set_org_config.call_args.args[1]["guardrails"]
    assert pushed["checks"]["prompt-injection"]["enabled"] is True
    assert pushed["checks"]["prompt-injection"]["action"] == "block"
    assert pushed["checks"]["prompt-injection"]["confidence_threshold"] == 0.45
    assert pushed["checks"]["pii-detection"]["enabled"] is True

    sync_resp = auth_client.post("/agentcc/guardrail-policies/sync/")
    assert sync_resp.status_code == status.HTTP_200_OK, sync_resp.json()
    resynced = client.return_value.set_org_config.call_args.args[1]["guardrails"]
    assert resynced["checks"]["prompt-injection"]["action"] == "block"
    assert resynced["checks"]["pii-detection"]["enabled"] is True


@pytest.mark.integration
@pytest.mark.api
@patch("agentcc.services.config_push.get_gateway_client")
def test_policy_sync_keeps_toggle_guardrail_check_and_named_policy_supersedes_alias(
    client, auth_client, organization
):
    _seed_active_config(organization)
    for name in ("pii-detection", "secret-detection"):
        resp = auth_client.post(
            "/agentcc/gateways/default/toggle-guardrail/",
            {"name": name, "enabled": True},
            format="json",
        )
        assert resp.status_code == status.HTTP_200_OK, resp.json()

    # Named policy using the legacy alias ("pii-detector") supersedes the
    # quick-editor entry ("pii-detection") cleanly without a collision error,
    # while the other quick-editor check ("secret-detection") survives.
    policy_resp = auth_client.post(
        "/agentcc/guardrail-policies/",
        {
            "name": "org-wide",
            "scope": "global",
            "mode": "enforce",
            "checks": [{"name": "pii-detector", "action": "warn"}],
        },
        format="json",
    )
    assert policy_resp.status_code == status.HTTP_200_OK, policy_resp.json()

    pushed = client.return_value.set_org_config.call_args.args[1]["guardrails"]
    assert pushed["checks"]["pii-detection"]["action"] == "warn"
    assert pushed["checks"]["secret-detection"]["enabled"] is True
    assert pushed["checks"]["secret-detection"]["action"] == "block"


@pytest.mark.integration
@pytest.mark.api
@patch("agentcc.services.config_push.get_gateway_client")
def test_deleting_global_policy_still_removes_its_checks_on_sync(
    client, auth_client, organization
):
    _seed_active_config(organization)
    alpha = _create_global_policy(
        organization,
        "Alpha",
        [
            {
                "name": "lakera-guard",
                "enabled": True,
                "action": "block",
                "config": {"provider": "lakera", "api_key": ENCRYPTED_SENTINEL},
            }
        ],
        {"lakera-guard": {"api_key": ALPHA_SECRET}},
    )
    assert sync_guardrail_policies(organization, push=False) is not False

    delete_resp = auth_client.delete(f"/agentcc/guardrail-policies/{alpha.id}/")
    assert delete_resp.status_code == status.HTTP_200_OK, delete_resp.json()

    active = _active_config(organization)
    assert active.guardrails["checks"] == {}
    pushed = client.return_value.set_org_config.call_args.args[1]["guardrails"]
    assert pushed["checks"] == {}


@pytest.mark.integration
@pytest.mark.api
@patch("agentcc.services.config_push.get_gateway_client")
def test_update_config_strips_unverified_policy_ref_and_mirrors_into_ui_policy(
    client, auth_client, organization
):
    _seed_active_config(organization)
    alpha = _create_global_policy(
        organization,
        "Alpha",
        [
            {
                "name": "lakera-guard",
                "enabled": True,
                "action": "block",
                "config": {"provider": "lakera", "api_key": ENCRYPTED_SENTINEL},
            }
        ],
        {"lakera-guard": {"api_key": ALPHA_SECRET}},
    )

    other_policy = AgentccGuardrailPolicy.no_workspace_objects.create(
        organization=organization,
        name="Beta",
        scope=AgentccGuardrailPolicy.SCOPE_KEY,
        mode=AgentccGuardrailPolicy.MODE_ENFORCE,
        is_active=False,
        checks=[
            {
                "name": "aporia-guard",
                "enabled": True,
                "action": "warn",
                "config": {"provider": "aporia", "api_key": ENCRYPTED_SENTINEL},
            }
        ],
        encrypted_check_configs=CredentialManager.encrypt(
            {"aporia-guard": {"api_key": OTHER_POLICY_SECRET}}
        ),
    )

    # Unresolved sentinel with a forged _policy ref is rejected with 400.
    forged_sentinel_resp = auth_client.post(
        "/agentcc/gateways/default/update-config/",
        {
            "guardrails": {
                "checks": {
                    "aporia-guard": {
                        "enabled": True,
                        "action": "warn",
                        "_policy": str(other_policy.id),
                        "config": {
                            "provider": "aporia",
                            "api_key": ENCRYPTED_SENTINEL,
                        },
                    }
                }
            }
        },
        format="json",
    )
    assert forged_sentinel_resp.status_code == status.HTTP_400_BAD_REQUEST
    assert OTHER_POLICY_SECRET not in json.dumps(forged_sentinel_resp.json())

    resp = auth_client.post(
        "/agentcc/gateways/default/update-config/",
        {
            "guardrails": {
                "checks": {
                    "aporia-guard": {
                        "enabled": False,
                        "action": "warn",
                        "_policy": str(other_policy.id),
                        "config": {
                            "provider": "aporia",
                        },
                    },
                    "prompt-injection": {
                        "enabled": True,
                        "action": "block",
                        "_policy": str(alpha.id),
                    },
                }
            }
        },
        format="json",
    )
    assert resp.status_code == status.HTTP_200_OK, resp.json()

    active = _active_config(organization)
    assert "_policy" not in active.guardrails["checks"]["aporia-guard"]
    assert "_policy" not in active.guardrails["checks"]["prompt-injection"]

    ui_policy = AgentccGuardrailPolicy.no_workspace_objects.get(
        organization=organization,
        name=UI_GUARDRAILS_POLICY_NAME,
        deleted=False,
    )
    assert {c["name"] for c in ui_policy.checks} == {
        "aporia-guard",
        "prompt-injection",
    }

    pushed = client.return_value.set_org_config.call_args.args[1]["guardrails"]
    assert (
        pushed["checks"]["aporia-guard"]["config"].get("api_key") != OTHER_POLICY_SECRET
    )
    assert OTHER_POLICY_SECRET not in json.dumps(pushed)

    synced = sync_guardrail_policies(organization, push=False)
    wire = _build_payload(str(organization.id), synced)["guardrails"]["checks"]
    assert "api_key" not in wire["aporia-guard"]["config"]
    assert wire["lakera-guard"]["config"]["api_key"] == ALPHA_SECRET
    assert wire["prompt-injection"]["enabled"] is True
    assert wire["prompt-injection"]["action"] == "block"


@pytest.mark.integration
@pytest.mark.api
@patch("agentcc.services.config_push.get_gateway_client")
def test_update_config_rotating_other_policy_secret_clears_stale_policy_metadata(
    client, auth_client, organization
):
    alpha = _create_global_policy(
        organization,
        "Alpha",
        [
            {
                "name": "lakera-guard",
                "enabled": True,
                "action": "block",
                "config": {"provider": "lakera", "api_key": ENCRYPTED_SENTINEL},
            }
        ],
        {"lakera-guard": {"api_key": ALPHA_SECRET}},
    )
    _seed_active_config(
        organization,
        {
            "checks": {
                "lakera-guard": {
                    "enabled": True,
                    "action": "block",
                    "config": {"provider": "lakera", "api_key": ENCRYPTED_SENTINEL},
                    "_policy": str(alpha.id),
                    "_policy_name": "Alpha",
                    "_mode": "enforce",
                    "_scope": "global",
                }
            }
        },
    )

    resp = auth_client.post(
        "/agentcc/gateways/default/update-config/",
        {
            "guardrails": {
                "checks": {
                    "lakera-guard": {
                        "enabled": True,
                        "action": "block",
                        "config": {"provider": "lakera", "api_key": QUICK_SECRET},
                    }
                }
            }
        },
        format="json",
    )
    assert resp.status_code == status.HTTP_200_OK, resp.json()

    active = _active_config(organization)
    ui_policy = AgentccGuardrailPolicy.no_workspace_objects.get(
        organization=organization,
        name=UI_GUARDRAILS_POLICY_NAME,
        deleted=False,
    )
    saved = active.guardrails["checks"]["lakera-guard"]
    assert saved["_policy"] == str(ui_policy.id)
    assert "_policy_name" not in saved
    assert "_mode" not in saved
    assert "_scope" not in saved
    assert QUICK_SECRET not in json.dumps(active.guardrails)

    pushed = client.return_value.set_org_config.call_args.args[1]["guardrails"]
    assert pushed["checks"]["lakera-guard"]["config"]["api_key"] == QUICK_SECRET
