"""Tests for refusing Overview toggle/update on policy-owned guardrails."""

import uuid
from unittest.mock import patch

import pytest
from rest_framework.test import APIClient

from accounts.models import Organization
from agentcc.models import AgentccGuardrailPolicy, AgentccOrgConfig
from agentcc.services.guardrail_sync import (
    UI_GUARDRAILS_POLICY_NAME,
    policy_owner_for_check,
    sync_guardrail_policies,
)

pytestmark = [pytest.mark.django_db, pytest.mark.api]

TOGGLE_URL = "/agentcc/gateways/default/toggle-guardrail/"
UPDATE_URL = "/agentcc/gateways/default/update-guardrail/"
GW_PUSH = "agentcc.views.gateway.push_org_config"


def _seed_active_config(
    organization: Organization, guardrails: dict, *, version: int = 1
) -> AgentccOrgConfig:
    return AgentccOrgConfig.no_workspace_objects.create(
        organization=organization,
        version=version,
        is_active=True,
        guardrails=guardrails,
    )


def test_toggle_guardrail_refuses_policy_owned_check_without_mutating_state(
    auth_client: APIClient, organization: Organization
) -> None:
    _seed_active_config(organization, {"checks": []})
    policy = AgentccGuardrailPolicy.no_workspace_objects.create(
        organization=organization,
        name="Prod Safety Policy",
        scope=AgentccGuardrailPolicy.SCOPE_GLOBAL,
        is_active=True,
        checks=[
            {
                "name": "pii-detection",
                "enabled": True,
                "action": "block",
                "confidence_threshold": 0.8,
                "config": {},
            }
        ],
    )
    sync_guardrail_policies(organization, push=False)
    before_config = AgentccOrgConfig.no_workspace_objects.get(
        organization=organization, is_active=True
    )
    before_version = before_config.version
    before_guardrails = before_config.guardrails

    with patch(GW_PUSH, return_value=True) as push:
        resp = auth_client.post(
            TOGGLE_URL,
            {"name": "pii-detection", "enabled": False},
            format="json",
        )

    assert resp.status_code == 400, resp.json()
    assert "Prod Safety Policy" in str(resp.json())
    push.assert_not_called()

    after_config = AgentccOrgConfig.no_workspace_objects.get(
        organization=organization, is_active=True
    )
    assert after_config.version == before_version
    assert after_config.guardrails == before_guardrails
    policy.refresh_from_db()
    assert policy.checks[0]["enabled"] is True


def test_update_guardrail_refuses_policy_owned_check_without_mutating_state(
    auth_client: APIClient, organization: Organization
) -> None:
    _seed_active_config(organization, {"checks": []})
    policy = AgentccGuardrailPolicy.no_workspace_objects.create(
        organization=organization,
        name="Strict PII Policy",
        scope=AgentccGuardrailPolicy.SCOPE_GLOBAL,
        is_active=True,
        checks=[
            {
                "name": "pii-detection",
                "enabled": True,
                "action": "block",
                "confidence_threshold": 0.8,
                "config": {},
            }
        ],
    )
    sync_guardrail_policies(organization, push=False)
    before_config = AgentccOrgConfig.no_workspace_objects.get(
        organization=organization, is_active=True
    )
    before_version = before_config.version
    before_guardrails = before_config.guardrails

    with patch(GW_PUSH, return_value=True) as push:
        resp = auth_client.post(
            UPDATE_URL,
            {
                "name": "pii-detection",
                "config": {"enabled": True, "action": "warn", "threshold": 0.5},
            },
            format="json",
        )

    assert resp.status_code == 400, resp.json()
    assert "Strict PII Policy" in str(resp.json())
    push.assert_not_called()

    after_config = AgentccOrgConfig.no_workspace_objects.get(
        organization=organization, is_active=True
    )
    assert after_config.version == before_version
    assert after_config.guardrails == before_guardrails
    policy.refresh_from_db()
    assert policy.checks[0]["action"] == "block"


def test_unowned_and_ui_guardrails_checks_remain_editable(
    auth_client: APIClient, organization: Organization
) -> None:
    ui_policy = AgentccGuardrailPolicy.no_workspace_objects.create(
        organization=organization,
        name=UI_GUARDRAILS_POLICY_NAME,
        scope=AgentccGuardrailPolicy.SCOPE_GLOBAL,
        is_active=True,
        checks=[
            {
                "name": "secret-detection",
                "enabled": True,
                "action": "block",
                "confidence_threshold": 0.8,
                "config": {},
            }
        ],
    )
    _seed_active_config(
        organization,
        {
            "checks": {
                "pii-detection": {
                    "enabled": True,
                    "action": "block",
                    "confidence_threshold": 0.8,
                    "config": {},
                },
                "secret-detection": {
                    "_policy": str(ui_policy.id),
                    "_policy_name": UI_GUARDRAILS_POLICY_NAME,
                    "enabled": True,
                    "action": "block",
                    "confidence_threshold": 0.8,
                    "config": {},
                },
            }
        },
    )

    with patch(GW_PUSH, return_value=True):
        resp_unowned_toggle = auth_client.post(
            TOGGLE_URL, {"name": "pii-detection", "enabled": False}, format="json"
        )
        resp_unowned_update = auth_client.post(
            UPDATE_URL,
            {
                "name": "pii-detection",
                "config": {"enabled": True, "action": "warn", "threshold": 0.6},
            },
            format="json",
        )
        resp_ui_toggle = auth_client.post(
            TOGGLE_URL, {"name": "secret-detection", "enabled": False}, format="json"
        )

    assert resp_unowned_toggle.status_code == 200, resp_unowned_toggle.json()
    assert resp_unowned_update.status_code == 200, resp_unowned_update.json()
    assert resp_ui_toggle.status_code == 200, resp_ui_toggle.json()


def test_policy_owner_for_check_returns_policy_id_and_name(
    organization: Organization,
) -> None:
    _seed_active_config(organization, {"checks": []})
    policy = AgentccGuardrailPolicy.no_workspace_objects.create(
        organization=organization,
        name="Named Global Policy",
        scope=AgentccGuardrailPolicy.SCOPE_GLOBAL,
        is_active=True,
        checks=[
            {
                "name": "pii-detection",
                "enabled": True,
                "action": "block",
                "confidence_threshold": 0.8,
                "config": {},
            }
        ],
    )
    sync_guardrail_policies(organization, push=False)
    active = AgentccOrgConfig.no_workspace_objects.get(
        organization=organization, is_active=True
    )

    assert policy_owner_for_check(organization, active.guardrails, "pii-detection") == (
        str(policy.id),
        "Named Global Policy",
    )


def test_standalone_and_orphaned_checks_remain_editable_with_named_policy(
    auth_client: APIClient, organization: Organization
) -> None:
    policy = AgentccGuardrailPolicy.no_workspace_objects.create(
        organization=organization,
        name="Named Org Policy",
        scope=AgentccGuardrailPolicy.SCOPE_GLOBAL,
        is_active=True,
        checks=[
            {
                "name": "pii-detection",
                "enabled": True,
                "action": "block",
                "confidence_threshold": 0.8,
                "config": {},
            }
        ],
    )
    orphan_policy_id = str(uuid.uuid4())
    _seed_active_config(
        organization,
        {
            "checks": {
                "pii-detection": {
                    "_policy": str(policy.id),
                    "_policy_name": policy.name,
                    "enabled": True,
                    "action": "block",
                    "confidence_threshold": 0.8,
                    "config": {},
                },
                "custom-standalone": {
                    "enabled": True,
                    "action": "block",
                    "confidence_threshold": 0.8,
                    "config": {},
                },
                "orphaned-check": {
                    "_policy": orphan_policy_id,
                    "enabled": True,
                    "action": "block",
                    "confidence_threshold": 0.8,
                    "config": {},
                },
            }
        },
    )
    active = AgentccOrgConfig.no_workspace_objects.get(
        organization=organization, is_active=True
    )
    assert policy_owner_for_check(organization, active.guardrails, "pii-detection") == (
        str(policy.id),
        "Named Org Policy",
    )
    assert (
        policy_owner_for_check(organization, active.guardrails, "custom-standalone")
        is None
    )
    assert (
        policy_owner_for_check(organization, active.guardrails, "orphaned-check")
        is None
    )

    with patch(GW_PUSH, return_value=True):
        resp_policy = auth_client.post(
            TOGGLE_URL, {"name": "pii-detection", "enabled": False}, format="json"
        )
        resp_standalone_toggle = auth_client.post(
            TOGGLE_URL, {"name": "custom-standalone", "enabled": False}, format="json"
        )
        resp_standalone_update = auth_client.post(
            UPDATE_URL,
            {
                "name": "custom-standalone",
                "config": {"enabled": True, "action": "warn", "threshold": 0.5},
            },
            format="json",
        )
        resp_orphan_toggle = auth_client.post(
            TOGGLE_URL, {"name": "orphaned-check", "enabled": False}, format="json"
        )

    assert resp_policy.status_code == 400, resp_policy.json()
    assert resp_standalone_toggle.status_code == 200, resp_standalone_toggle.json()
    assert resp_standalone_update.status_code == 200, resp_standalone_update.json()
    assert resp_orphan_toggle.status_code == 200, resp_orphan_toggle.json()
