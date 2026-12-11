"""Tests for budget key validation, nullable timeout_ms patch, guardrail secret masking, and reviewer-owned feedback."""

from unittest.mock import patch

import pytest
from django.contrib.auth import get_user_model
from rest_framework import status

from accounts.models import Organization
from accounts.models.organization_membership import OrganizationMembership
from agentcc.models import (
    AgentccAPIKey,
    AgentccGuardrailFeedback,
    AgentccOrgConfig,
    AgentccRequestLog,
)
from agentcc.serializers.org_config import AgentccOrgConfigSerializer
from agentcc.services.budget_validation import (
    budget_keys_validation_error,
    match_budget_keys,
)
from agentcc.services.org_config_secrets import mask_guardrail_secrets
from agentcc.services.outbound_settings import ENCRYPTED_SENTINEL
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles

User = get_user_model()


def _make_org_and_user(email: str, org=None, workspace=None):
    from conftest import WorkspaceAwareAPIClient

    if org is None:
        org = Organization.objects.create(name=f"Org {email}")
    user = User.objects.create_user(
        email=email,
        password="TestPassword!123",
        name=email.split("@")[0],
        organization=org,
        organization_role=OrganizationRoles.OWNER,
    )
    OrganizationMembership.no_workspace_objects.get_or_create(
        organization=org,
        user=user,
        defaults={
            "role": OrganizationRoles.OWNER,
            "level": Level.OWNER,
            "is_active": True,
        },
    )
    client = WorkspaceAwareAPIClient()
    client.force_authenticate(user=user)
    if workspace is not None:
        client.set_workspace(workspace)
    return org, user, client


@pytest.mark.django_db
class TestBudgetKeyValidationAndTimeoutClear:
    def test_budget_key_matching_and_validation(self, organization):
        api_key = AgentccAPIKey.no_workspace_objects.create(
            organization=organization,
            name="prod-app-key",
            gateway_key_id="gw_key_prod_1",
            key_prefix="sk-agentcc-prod",
            status="active",
        )

        valid_budgets = {
            "enabled": True,
            "keys": {
                "prod-app-key": {"limit": 50, "period": "monthly"},
                "gw_key_prod_1": {"limit": 25, "period": "daily"},
            },
        }
        assert budget_keys_validation_error(organization, valid_budgets) is None
        matches = match_budget_keys(organization, valid_budgets)
        assert matches["prod-app-key"]["matched"] is True
        assert matches["prod-app-key"]["key_id"] == str(api_key.id)
        assert matches["gw_key_prod_1"]["matched"] is True

        invalid_budgets = {
            "enabled": True,
            "keys": {"nonexistent-key": {"limit": 10, "period": "daily"}},
        }
        err = budget_keys_validation_error(organization, invalid_budgets)
        assert err is not None
        assert "nonexistent-key" in err

    @patch("agentcc.views.gateway.push_org_config", return_value=True)
    def test_update_config_allows_null_timeout_ms_to_clear_timeout(
        self, mock_push, auth_client, organization
    ):
        AgentccOrgConfig.no_workspace_objects.create(
            organization=organization,
            version=1,
            is_active=True,
            guardrails={"fail_open": True, "timeout_ms": 2500, "checks": {}},
        )

        resp = auth_client.post(
            "/agentcc/gateways/default/update-config/",
            {"guardrails": {"timeout_ms": None}},
            format="json",
        )
        assert resp.status_code == status.HTTP_200_OK, resp.json()
        active = AgentccOrgConfig.no_workspace_objects.get(
            organization=organization, is_active=True, deleted=False
        )
        assert "timeout_ms" not in (active.guardrails or {})

    @patch("agentcc.views.gateway.push_org_config", return_value=True)
    def test_update_config_and_org_configs_reject_unknown_budget_key(
        self, mock_push, auth_client, organization
    ):
        AgentccOrgConfig.no_workspace_objects.create(
            organization=organization, version=1, is_active=True
        )
        AgentccAPIKey.no_workspace_objects.create(
            organization=organization,
            name="real-key",
            gateway_key_id="gw_real_1",
            key_prefix="sk-agentcc-real",
            status="active",
        )

        bad_patch = auth_client.post(
            "/agentcc/gateways/default/update-config/",
            {"budgets": {"enabled": True, "keys": {"ghost-key": {"limit": 5}}}},
            format="json",
        )
        assert bad_patch.status_code == status.HTTP_400_BAD_REQUEST

        good_patch = auth_client.post(
            "/agentcc/gateways/default/update-config/",
            {"budgets": {"enabled": True, "keys": {"real-key": {"limit": 5}}}},
            format="json",
        )
        assert good_patch.status_code == status.HTTP_200_OK, good_patch.json()

        bad_org_cfg = auth_client.post(
            "/agentcc/org-configs/",
            {"budgets": {"enabled": True, "keys": {"missing-key": {"limit": 10}}}},
            format="json",
        )
        assert bad_org_cfg.status_code == status.HTTP_400_BAD_REQUEST


@pytest.mark.django_db
class TestGuardrailSecretMaskingReadsAndDiffs:
    def test_guardrail_secrets_masked_nested_and_one_level_up_on_serializer_and_diff(
        self, auth_client, organization
    ):
        v1 = AgentccOrgConfig.no_workspace_objects.create(
            organization=organization,
            version=1,
            is_active=False,
            guardrails={
                "api_key": "top-level-secret-v1",
                "checks": {
                    "lakera-guard": {
                        "enabled": True,
                        "api_key": "one-level-up-secret-v1",
                        "config": {
                            "provider": "lakera",
                            "api_key": "nested-secret-v1",
                            "headers": {"Authorization": "Bearer raw-token-v1"},
                        },
                    }
                },
            },
        )
        v2 = AgentccOrgConfig.no_workspace_objects.create(
            organization=organization,
            version=2,
            is_active=True,
            guardrails={
                "api_key": "top-level-secret-v2",
                "checks": {
                    "lakera-guard": {
                        "enabled": True,
                        "api_key": "one-level-up-secret-v2",
                        "config": {
                            "provider": "lakera",
                            "api_key": "nested-secret-v2",
                            "headers": {"Authorization": "Bearer raw-token-v2"},
                        },
                    }
                },
            },
        )

        # Serializer direct check
        serialized = AgentccOrgConfigSerializer(v2).data
        gr = serialized["guardrails"]
        assert gr["api_key"] == ENCRYPTED_SENTINEL
        assert gr["checks"]["lakera-guard"]["api_key"] == ENCRYPTED_SENTINEL
        assert gr["checks"]["lakera-guard"]["config"]["api_key"] == ENCRYPTED_SENTINEL
        assert (
            gr["checks"]["lakera-guard"]["config"]["headers"]["Authorization"]
            == ENCRYPTED_SENTINEL
        )
        assert gr["checks"]["lakera-guard"]["config"]["provider"] == "lakera"

        # Single-version GET
        single = auth_client.get(f"/agentcc/org-configs/{v1.id}/")
        assert single.status_code == status.HTTP_200_OK
        single_text = str(single.json())
        for raw in (
            "top-level-secret-v1",
            "one-level-up-secret-v1",
            "nested-secret-v1",
            "raw-token-v1",
        ):
            assert raw not in single_text

        # Diff endpoint
        diff_resp = auth_client.get(
            f"/agentcc/org-configs/{v2.id}/diff/?compare_to={v1.id}"
        )
        assert diff_resp.status_code == status.HTTP_200_OK
        diff_text = str(diff_resp.json())
        for raw in (
            "top-level-secret-v1",
            "top-level-secret-v2",
            "one-level-up-secret-v1",
            "one-level-up-secret-v2",
            "nested-secret-v1",
            "nested-secret-v2",
            "raw-token-v1",
            "raw-token-v2",
        ):
            assert raw not in diff_text

        # Helper unit check
        masked = mask_guardrail_secrets(
            {"rules": [{"name": "pangea", "token": "pangea-raw-tok"}]}
        )
        assert masked["rules"][0]["token"] == ENCRYPTED_SENTINEL


@pytest.mark.django_db
class TestGuardrailFeedbackReviewerOwnership:
    def test_two_reviewer_mine_filter_upsert_and_403_on_patch_and_delete(
        self, auth_client, user, organization, workspace
    ):
        _, bob, bob_client = _make_org_and_user(
            "bob-fb@example.test", org=organization, workspace=workspace
        )

        req_log = AgentccRequestLog.no_workspace_objects.create(
            organization=organization,
            request_id="req-fb-1",
            model="gpt-4o-mini",
            provider="openai",
        )

        # Alice creates feedback
        r1 = auth_client.post(
            "/agentcc/guardrail-feedback/",
            {
                "request_log": str(req_log.id),
                "check_name": "pii-detection",
                "feedback": "false_positive",
                "comment": "initial",
            },
            format="json",
        )
        assert r1.status_code == status.HTTP_200_OK, r1.json()
        alice_row_id = r1.json()["result"]["id"]

        # Alice re-submits for same (request_log, check_name) -> upserts her row (1 per reviewer)
        r2 = auth_client.post(
            "/agentcc/guardrail-feedback/",
            {
                "request_log": str(req_log.id),
                "check_name": "pii-detection",
                "feedback": "correct",
                "comment": "updated",
            },
            format="json",
        )
        assert r2.status_code == status.HTTP_200_OK
        assert r2.json()["result"]["id"] == alice_row_id
        assert (
            AgentccGuardrailFeedback.no_workspace_objects.filter(
                organization=organization, created_by=user, deleted=False
            ).count()
            == 1
        )

        # Bob creates his own feedback on same request_log/check
        r_bob = bob_client.post(
            "/agentcc/guardrail-feedback/",
            {
                "request_log": str(req_log.id),
                "check_name": "pii-detection",
                "feedback": "unsure",
                "comment": "bob view",
            },
            format="json",
        )
        assert r_bob.status_code == status.HTTP_200_OK
        bob_row_id = r_bob.json()["result"]["id"]
        assert bob_row_id != alice_row_id

        # mine=true returns only the caller's row
        mine_alice = auth_client.get(
            f"/agentcc/guardrail-feedback/?request_log_id={req_log.id}&mine=true"
        )
        assert mine_alice.status_code == status.HTTP_200_OK
        assert [row["id"] for row in mine_alice.json()["result"]] == [alice_row_id]

        # Bob cannot PATCH Alice's row -> 403 feedback_not_yours
        patch_resp = bob_client.patch(
            f"/agentcc/guardrail-feedback/{alice_row_id}/",
            {"feedback": "false_negative"},
            format="json",
        )
        assert patch_resp.status_code == status.HTTP_403_FORBIDDEN
        assert patch_resp.json().get("code") == "feedback_not_yours"

        # Bob cannot DELETE Alice's row -> 403 feedback_not_yours
        del_resp = bob_client.delete(f"/agentcc/guardrail-feedback/{alice_row_id}/")
        assert del_resp.status_code == status.HTTP_403_FORBIDDEN
        assert del_resp.json().get("code") == "feedback_not_yours"

        # Alice CAN delete her own row
        own_del = auth_client.delete(f"/agentcc/guardrail-feedback/{alice_row_id}/")
        assert own_del.status_code == status.HTTP_200_OK
        bob_client.stop_workspace_injection()
