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
from agentcc.services.config_push import _build_payload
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

        # The gateway matches key budgets only by gateway key id or key name,
        # so the Django key UUID and the key prefix must be refused at save.
        for bad_ident in (str(api_key.id), "sk-agentcc-prod"):
            form_budgets = {
                "enabled": True,
                "keys": {bad_ident: {"limit": 10, "period": "daily"}},
            }
            form_err = budget_keys_validation_error(organization, form_budgets)
            assert form_err is not None
            assert bad_ident in form_err
            assert (
                match_budget_keys(organization, form_budgets)[bad_ident]["matched"]
                is False
            )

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

    @patch("agentcc.views.gateway.push_org_config", return_value=True)
    def test_model_limits_hold_alone_only_where_the_budget_says_so(
        self, mock_push, auth_client, organization
    ):
        users = {
            "alice": {"limit": 0, "per_model": {"gpt-4o": 5}},
            "bob": {"limit": 0, "per_model": {"gpt-4o": 5}, "per_model_alone": True},
        }
        resp = auth_client.post(
            "/agentcc/gateways/default/update-config/",
            {"budgets": {"enabled": True, "users": users}},
            format="json",
        )
        assert resp.status_code == status.HTTP_200_OK, resp.json()

        active = AgentccOrgConfig.no_workspace_objects.get(
            organization=organization, is_active=True, deleted=False
        )
        sent = _build_payload(str(organization.pk), active)["budgets"]["users"]
        assert "per_model_alone" not in sent["alice"]
        assert sent["bob"]["per_model_alone"] is True

    @pytest.mark.parametrize("saved_under", ["id", "key_prefix"])
    @patch(
        "agentcc.views.org_config.AgentccOrgConfigViewSet._push_config_to_gateway",
        return_value=True,
    )
    @patch("agentcc.views.gateway.push_org_config", return_value=True)
    def test_stored_unmatched_budget_key_does_not_block_other_saves(
        self, _push, _push_version, auth_client, organization, saved_under
    ):
        api_key = AgentccAPIKey.no_workspace_objects.create(
            organization=organization,
            name="real-key",
            gateway_key_id="gw_real_1",
            key_prefix="sk-agentcc-real",
            status="active",
        )
        stored_ident = str(getattr(api_key, saved_under))
        stored_keys = {stored_ident: {"limit": 5, "period": "daily"}}
        AgentccOrgConfig.no_workspace_objects.create(
            organization=organization,
            version=1,
            is_active=True,
            budgets={"enabled": True, "keys": stored_keys},
        )

        def active_budgets():
            return AgentccOrgConfig.no_workspace_objects.get(
                organization=organization, is_active=True, deleted=False
            ).budgets

        set_budget = auth_client.post(
            "/agentcc/gateways/default/set-budget/",
            {"level": "org_limit", "config": {"limit": 100, "on_exceed": "warn"}},
            format="json",
        )
        assert set_budget.status_code == status.HTTP_200_OK, set_budget.json()
        assert active_budgets()["org_limit"] == {"limit": 100, "on_exceed": "warn"}
        assert active_budgets()["keys"] == stored_keys

        update_config = auth_client.post(
            "/agentcc/gateways/default/update-config/",
            {"budgets": {"teams": {"core": {"limit": 7, "period": "daily"}}}},
            format="json",
        )
        assert update_config.status_code == status.HTTP_200_OK, update_config.json()
        assert active_budgets()["teams"] == {"core": {"limit": 7, "period": "daily"}}
        assert active_budgets()["keys"] == stored_keys

        # A page that saves another section sends the stored budgets back.
        new_version = auth_client.post(
            "/agentcc/org-configs/",
            {"routing": {"strategy": "round_robin"}, "budgets": active_budgets()},
            format="json",
        )
        assert new_version.status_code == status.HTTP_200_OK, new_version.json()
        assert active_budgets()["keys"] == stored_keys

        # An identifier the save adds is still refused, and the only one named.
        with_new_key = {**stored_keys, "ghost-key": {"limit": 5, "period": "daily"}}
        for url, body in (
            (
                "/agentcc/gateways/default/set-budget/",
                {"level": "keys", "config": with_new_key},
            ),
            (
                "/agentcc/gateways/default/update-config/",
                {"budgets": {"keys": with_new_key}},
            ),
            ("/agentcc/org-configs/", {"budgets": {"keys": with_new_key}}),
        ):
            refused = auth_client.post(url, body, format="json")
            assert refused.status_code == status.HTTP_400_BAD_REQUEST, url
            assert "ghost-key" in str(refused.json())
            assert stored_ident not in str(refused.json())
        assert active_budgets()["keys"] == stored_keys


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


@pytest.mark.django_db
class TestGatewayCacheEnforcedProbeAndGuardrailSecretHardening:
    def test_gateway_config_probes_org_sections_enforced_for_cache_enabled(
        self, auth_client, organization
    ):
        """GET /agentcc/gateways/<id>/config/ probes /-/config
        org_sections_enforced / org_sections_not_enforced for gateway.cache_enabled."""
        from unittest.mock import MagicMock, patch

        AgentccOrgConfig.no_workspace_objects.create(
            organization=organization,
            version=1,
            is_active=True,
            cache={"enabled": True, "backend": "memory"},
        )

        # 1) org_sections_enforced omits "cache" -> cache_enabled=False
        mock_client = MagicMock()
        mock_client.health_check.return_value = {"status": "ok"}
        mock_client.get_config.return_value = {
            "org_sections_enforced": ["guardrails", "budgets"],
        }
        with patch(
            "agentcc.views.gateway.get_gateway_client", return_value=mock_client
        ):
            resp = auth_client.get("/agentcc/gateways/default/config/")
        assert resp.status_code == status.HTTP_200_OK, resp.json()
        gw = resp.json()["result"]["gateway"]
        assert gw["status"] == "healthy"
        assert gw["cache_enabled"] is False
        assert gw["org_sections_enforced"] == ["guardrails", "budgets"]

        # 2) org_sections_enforced includes "cache" -> cache_enabled=True
        mock_client.get_config.return_value = {
            "org_sections_enforced": ["cache", "guardrails"],
        }
        with patch(
            "agentcc.views.gateway.get_gateway_client", return_value=mock_client
        ):
            resp2 = auth_client.get("/agentcc/gateways/default/config/")
        assert resp2.status_code == status.HTTP_200_OK
        assert resp2.json()["result"]["gateway"]["cache_enabled"] is True

        # 3) org_sections_not_enforced explicitly marks cache disabled -> cache_enabled=False
        mock_client.get_config.return_value = {
            "org_sections_enforced": ["cache"],
            "org_sections_not_enforced": {"cache": "disabled"},
        }
        with patch(
            "agentcc.views.gateway.get_gateway_client", return_value=mock_client
        ):
            resp3 = auth_client.get("/agentcc/gateways/default/config/")
        assert resp3.status_code == status.HTTP_200_OK
        assert resp3.json()["result"]["gateway"]["cache_enabled"] is False

    def test_update_guardrail_refuses_plaintext_secrets_and_org_config_encrypts_list_checks_and_scrubs_rows(
        self, auth_client, organization, settings
    ):
        from cryptography.fernet import Fernet

        settings.INTEGRATION_ENCRYPTION_KEY = Fernet.generate_key().decode()
        settings.INTEGRATION_ENCRYPTION_KEY_EPHEMERAL = False
        """SENSITIVE_KEYS includes token, client_id, client_secret
        - update-guardrail refuses plaintext secrets (400) and allows sentinel/non-secret edits
        - POST /agentcc/org-configs/ encrypts list-shaped guardrails.checks
        - scrub_existing_guardrail_secrets migrates & scrubs pre-existing plaintext rows"""
        from unittest.mock import patch

        from agentcc.models.guardrail_policy import AgentccGuardrailPolicy
        from agentcc.serializers.guardrail_policy import _decrypt_secrets
        from agentcc.services.org_config_secrets import (
            scrub_existing_guardrail_secrets,
        )
        from agentcc.services.outbound_settings import SENSITIVE_KEYS

        assert {"token", "client_id", "client_secret"}.issubset(SENSITIVE_KEYS)

        # 1) update-guardrail refuses plaintext api_key / token / client_id / client_secret
        for secret_field, secret_val in (
            ("api_key", "raw-guardrail-api-val"),
            ("token", "raw-pangea-token-val"),
            ("client_id", "raw-oauth-client-id"),
            ("client_secret", "raw-oauth-client-secret"),
        ):
            resp = auth_client.post(
                "/agentcc/gateways/default/update-guardrail/",
                {
                    "name": "lakera-guard",
                    "config": {"enabled": True, "config": {secret_field: secret_val}},
                },
                format="json",
            )
            assert resp.status_code == status.HTTP_400_BAD_REQUEST, (
                secret_field,
                resp.status_code,
                resp.json(),
            )
            assert "encrypted" in str(resp.json()).lower()

        # 2) POST /agentcc/org-configs/ with list-shaped guardrails.checks encrypts secrets
        with patch(
            "agentcc.views.org_config.push_active_org_config",
            return_value=(True, 1),
        ):
            create_resp = auth_client.post(
                "/agentcc/org-configs/",
                {
                    "guardrails": {
                        "checks": [
                            {
                                "name": "pangea-guard",
                                "enabled": True,
                                "action": "block",
                                "config": {
                                    "token": "pangea-list-secret-val",
                                    "client_id": "cid-list-val",
                                    "client_secret": "csec-list-val",
                                },
                            }
                        ]
                    }
                },
                format="json",
            )
        assert create_resp.status_code in (
            status.HTTP_200_OK,
            status.HTTP_201_CREATED,
        ), create_resp.json()
        latest_cfg = (
            AgentccOrgConfig.no_workspace_objects.filter(
                organization=organization, is_active=True
            )
            .order_by("-version")
            .first()
        )
        assert latest_cfg is not None
        assert isinstance(latest_cfg.guardrails["checks"], list)
        stored_cfg = latest_cfg.guardrails["checks"][0]["config"]
        assert stored_cfg["token"] == ENCRYPTED_SENTINEL
        assert stored_cfg["client_id"] == ENCRYPTED_SENTINEL
        assert stored_cfg["client_secret"] == ENCRYPTED_SENTINEL

        policy = AgentccGuardrailPolicy.no_workspace_objects.get(
            organization=organization, name="__ui_guardrails__", deleted=False
        )
        decrypted = _decrypt_secrets(policy.encrypted_check_configs)
        assert decrypted["pangea-guard"]["token"] == "pangea-list-secret-val"
        assert decrypted["pangea-guard"]["client_id"] == "cid-list-val"
        assert decrypted["pangea-guard"]["client_secret"] == "csec-list-val"

        # 3) Existing-row scrubbing migrates pre-existing plaintext rows to encrypted policy
        legacy_row = AgentccOrgConfig.no_workspace_objects.create(
            organization=organization,
            version=latest_cfg.version + 1,
            is_active=False,
            guardrails={
                "checks": {
                    "zscaler-guard": {
                        "enabled": True,
                        "api_key": "legacy-top-level-key",
                        "config": {"client_secret": "legacy-nested-secret"},
                    }
                }
            },
        )
        summary = scrub_existing_guardrail_secrets(organization=organization)
        assert summary["rows_scrubbed"] == 1
        assert summary["secrets_migrated"] >= 2
        legacy_row.refresh_from_db()
        assert (
            legacy_row.guardrails["checks"]["zscaler-guard"]["api_key"]
            == ENCRYPTED_SENTINEL
        )
        assert (
            legacy_row.guardrails["checks"]["zscaler-guard"]["config"]["client_secret"]
            == ENCRYPTED_SENTINEL
        )
        policy.refresh_from_db()
        decrypted_after = _decrypt_secrets(policy.encrypted_check_configs)
        assert decrypted_after["zscaler-guard"]["api_key"] == "legacy-top-level-key"
        assert (
            decrypted_after["zscaler-guard"]["client_secret"] == "legacy-nested-secret"
        )
