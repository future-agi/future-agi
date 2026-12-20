"""A credentialed rule saved beside a policy checks list keeps its secret encrypted."""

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

RULE_SECRET = "sk-rule-beside-checks-list"


@pytest.fixture(autouse=True)
def _encryption_key(settings):
    settings.INTEGRATION_ENCRYPTION_KEY = Fernet.generate_key().decode()


def _active_config(organization):
    return AgentccOrgConfig.no_workspace_objects.get(
        organization=organization, is_active=True, deleted=False
    )


def _ui_policy(organization):
    return AgentccGuardrailPolicy.no_workspace_objects.get(
        organization=organization, name=UI_GUARDRAILS_POLICY_NAME, deleted=False
    )


def _seed_policy_checks_list(organization):
    AgentccOrgConfig.no_workspace_objects.create(
        organization=organization, version=1, is_active=True, guardrails={}
    )
    policy = AgentccGuardrailPolicy.no_workspace_objects.create(
        organization=organization,
        name="Policy checks",
        scope=AgentccGuardrailPolicy.SCOPE_GLOBAL,
        mode=AgentccGuardrailPolicy.MODE_ENFORCE,
        is_active=True,
        priority=100,
        checks=[
            {
                "name": "pii-detection",
                "enabled": True,
                "action": "block",
                "threshold": 0.8,
                "config": {},
            }
        ],
    )
    assert sync_guardrail_policies(organization, push=False) is not False
    checks = _active_config(organization).guardrails["checks"]
    assert isinstance(checks, list)
    assert [c.get("_policy") for c in checks] == [str(policy.id)]
    return policy, checks


def _partner_rule(api_key):
    return {
        "name": "lakera-guard",
        "stage": "pre",
        "mode": "sync",
        "action": "block",
        "threshold": 0.7,
        "enabled": True,
        "config": {"provider": "lakera", "api_key": api_key},
    }


@pytest.mark.integration
@pytest.mark.api
@patch("agentcc.services.config_push.get_gateway_client")
def test_rule_secret_beside_policy_checks_list_is_encrypted_and_linked(
    client, auth_client, organization
):
    policy, checks = _seed_policy_checks_list(organization)

    resp = auth_client.post(
        "/agentcc/org-configs/",
        {
            "guardrails": {
                "fail_open": False,
                "pipeline_mode": "parallel",
                "checks": checks,
                "rules": [_partner_rule(RULE_SECRET)],
            }
        },
        format="json",
    )
    assert resp.status_code == status.HTTP_200_OK, resp.json()
    assert RULE_SECRET not in json.dumps(resp.json())

    active = _active_config(organization)
    assert RULE_SECRET not in json.dumps(active.guardrails)
    assert active.guardrails["checks"] == checks
    ui_policy = _ui_policy(organization)
    (rule,) = active.guardrails["rules"]
    assert rule["_policy"] == str(ui_policy.id)
    assert rule["stage"] == "pre"
    assert rule["config"] == {"provider": "lakera", "api_key": ENCRYPTED_SENTINEL}
    assert CredentialManager.decrypt(ui_policy.encrypted_check_configs) == {
        "lakera-guard": {"api_key": RULE_SECRET}
    }
    assert [c["name"] for c in ui_policy.checks] == ["lakera-guard"]

    pushed = client.return_value.set_org_config.call_args.args[1]["guardrails"]
    assert pushed["checks"]["lakera-guard"]["config"]["api_key"] == RULE_SECRET

    # Saving the config as a read returns it (masked) keeps the link and secret.
    read = auth_client.get("/agentcc/org-configs/active/").json()["result"]
    read_guardrails = read["guardrails"]
    assert RULE_SECRET not in json.dumps(read_guardrails)
    resave = auth_client.post(
        "/agentcc/org-configs/",
        {"guardrails": {**read_guardrails, "fail_open": True}},
        format="json",
    )
    assert resave.status_code == status.HTTP_200_OK, resave.json()
    active = _active_config(organization)
    assert active.guardrails["fail_open"] is True
    assert active.guardrails["checks"] == checks
    (rule,) = active.guardrails["rules"]
    assert rule["_policy"] == str(ui_policy.id)
    assert rule["config"]["api_key"] == ENCRYPTED_SENTINEL
    pushed = client.return_value.set_org_config.call_args.args[1]["guardrails"]
    assert pushed["checks"]["lakera-guard"]["config"]["api_key"] == RULE_SECRET

    # A later policy sync keeps the policy's check, the rule's link and the
    # credential the gateway receives.
    synced = sync_guardrail_policies(organization, push=False)
    wire = _build_payload(str(organization.id), synced)["guardrails"]["checks"]
    assert wire["lakera-guard"]["config"]["api_key"] == RULE_SECRET
    active = _active_config(organization)
    by_name = {c["name"]: c for c in active.guardrails["checks"]}
    assert by_name["pii-detection"]["_policy"] == str(policy.id)
    (rule,) = active.guardrails["rules"]
    assert rule["_policy"] == str(ui_policy.id)
    assert rule["config"]["api_key"] == ENCRYPTED_SENTINEL
    assert RULE_SECRET not in json.dumps(active.guardrails)


@pytest.mark.integration
@pytest.mark.api
@patch("agentcc.services.config_push.get_gateway_client")
def test_rule_without_secret_beside_checks_list_creates_no_ui_policy(
    client, auth_client, organization
):
    _policy, checks = _seed_policy_checks_list(organization)
    rule = _partner_rule(ENCRYPTED_SENTINEL)
    rule["config"] = {"provider": "lakera"}

    resp = auth_client.post(
        "/agentcc/org-configs/",
        {"guardrails": {"checks": checks, "rules": [rule]}},
        format="json",
    )
    assert resp.status_code == status.HTTP_200_OK, resp.json()
    active = _active_config(organization)
    assert active.guardrails["rules"] == [rule]
    assert active.guardrails["checks"] == checks
    assert not AgentccGuardrailPolicy.no_workspace_objects.filter(
        organization=organization, name=UI_GUARDRAILS_POLICY_NAME
    ).exists()
