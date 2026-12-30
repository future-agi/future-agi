"""Regression tests for Round-3 AI Gateway fixes:

1. Default request logging ON (raw_050) for fresh orgs while honoring explicit ZDR OFF.
2. DELETE /agentcc/gateways/{id}/update-guardrail/ removes rules from all stored shapes
   (rules list, checks dict, checks list + backing global policies) and returns 404 when absent.
3. Saving/syncing a key-scoped guardrail policy never wipes org-wide rules or pipeline settings.
4. Future AGI Eval guardrail with empty base_url aligns loopback origins to FI_BASE_URL (OME-1802).
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from rest_framework.request import Request
from rest_framework.test import APIRequestFactory

from accounts.models.organization import Organization
from agentcc.services import config_push, guardrail_sync, log_ingestion
from agentcc.views.gateway import (
    AgentccGatewayViewSet,
    _GuardrailRuleNotFound,
    _remove_guardrail_rule,
)
from agentcc.views.guardrail_policy import AgentccGuardrailPolicyViewSet


class TestDefaultRequestLogStorageMode:
    """Bug 1: Fresh orgs default to logging ON; explicit ZDR OFF still drops logs."""

    def test_fresh_org_without_retention_row_defaults_to_raw_050(self):
        org = SimpleNamespace(id="org-fresh-1")
        fake_qs = MagicMock()
        fake_qs.only.return_value.first.return_value = None
        fake_qs.values_list.return_value.first.return_value = None
        fake_model = MagicMock()
        fake_model.objects.filter.return_value = fake_qs
        empty_org_cfg_qs = MagicMock()
        empty_org_cfg_qs.values_list.return_value.first.return_value = None

        with (
            patch.dict(
                "sys.modules",
                {
                    "ee.usage.models.retention_policy": SimpleNamespace(
                        OrganizationRetentionPolicy=fake_model
                    ),
                    "ee.usage.models.usage": SimpleNamespace(
                        PlanEntitlement=fake_model
                    ),
                },
            ),
            patch(
                "agentcc.models.org_config.AgentccOrgConfig.no_workspace_objects.filter",
                return_value=empty_org_cfg_qs,
            ),
        ):
            assert log_ingestion._gateway_log_storage_mode(org) == "raw_050"

    def test_oss_without_retention_model_defaults_to_raw_050(self):
        org = SimpleNamespace(id="org-oss-1")
        empty_org_cfg_qs = MagicMock()
        empty_org_cfg_qs.values_list.return_value.first.return_value = None
        with (
            patch.dict(
                "sys.modules",
                {
                    "ee.usage.models.retention_policy": None,
                    "ee.usage.models.usage": None,
                },
            ),
            patch(
                "agentcc.models.org_config.AgentccOrgConfig.no_workspace_objects.filter",
                return_value=empty_org_cfg_qs,
            ),
        ):
            assert log_ingestion._gateway_log_storage_mode(org) == "raw_050"

    @pytest.mark.parametrize("mode", ["off", "OFF", "zdr", "ZDR"])
    def test_explicit_zdr_off_returns_off_and_skips_storage(self, mode):
        org = SimpleNamespace(id=str(uuid.uuid4()))
        fake_policy = SimpleNamespace(gateway_log_storage_mode=mode)
        fake_qs = MagicMock()
        fake_qs.only.return_value.first.return_value = fake_policy
        fake_model = MagicMock()
        fake_model.objects.filter.return_value = fake_qs

        with (
            patch.dict(
                "sys.modules",
                {
                    "ee.usage.models.retention_policy": SimpleNamespace(
                        OrganizationRetentionPolicy=fake_model
                    )
                },
            ),
            patch.object(log_ingestion, "_save_request_logs") as save_mock,
            patch("agentcc.services.request_metrics._take", side_effect=set),
        ):
            assert log_ingestion._gateway_log_storage_mode(org) == "off"
            stored = log_ingestion._ingest_org_logs(
                org,
                [
                    {
                        "request_id": "req-zdr-1",
                        "model": "gpt-4o-mini",
                        "status_code": 200,
                    }
                ],
            )
            assert stored == 0
            save_mock.assert_not_called()

    @pytest.mark.django_db  # the rows are saved in a transaction
    def test_fresh_org_ingests_and_stores_first_gateway_call(self):
        org = Organization(id=uuid.uuid4(), name="Fresh Test Org")
        fake_qs = MagicMock()
        fake_qs.only.return_value.first.return_value = None
        fake_qs.values_list.return_value.first.return_value = None
        fake_model = MagicMock()
        fake_model.objects.filter.return_value = fake_qs

        saved_objects = []

        def fake_save(_org, objs):
            for idx, obj in enumerate(objs, start=1):
                obj.id = f"log-{idx}"
            saved_objects.extend(objs)
            return set(), set()

        filter_qs = MagicMock()
        filter_qs.values_list.return_value = ["log-1"]

        empty_org_cfg_qs = MagicMock()
        empty_org_cfg_qs.values_list.return_value.first.return_value = None

        with (
            patch.dict(
                "sys.modules",
                {
                    "ee.usage.models.retention_policy": SimpleNamespace(
                        OrganizationRetentionPolicy=fake_model
                    ),
                    "ee.usage.models.usage": SimpleNamespace(
                        PlanEntitlement=fake_model
                    ),
                },
            ),
            patch(
                "agentcc.models.org_config.AgentccOrgConfig.no_workspace_objects.filter",
                return_value=empty_org_cfg_qs,
            ),
            patch.object(log_ingestion, "_save_request_logs", side_effect=fake_save),
            patch.object(
                log_ingestion.AgentccRequestLog.no_workspace_objects,
                "using",
                return_value=MagicMock(filter=MagicMock(return_value=filter_qs)),
            ),
            patch.object(log_ingestion, "_dispatch_webhook_events"),
            patch.object(log_ingestion, "_send_email_alerts"),
            patch.object(log_ingestion, "_ensure_sessions_exist"),
            patch.object(log_ingestion.AgentccAPIKey.no_workspace_objects, "filter"),
        ):
            stored = log_ingestion._ingest_org_logs(
                org,
                [
                    {
                        "request_id": "req-first-1",
                        "model": "openai/gpt-4o-mini",
                        "provider": "openai",
                        "status_code": 200,
                        "prompt_tokens": 12,
                        "completion_tokens": 8,
                        "total_tokens": 20,
                    }
                ],
            )
            assert stored == 1
            assert len(saved_objects) == 1
            assert saved_objects[0].request_id == "req-first-1"

    def test_lookup_error_fails_closed_to_off(self):
        org = SimpleNamespace(id="org-err-1")
        fake_model = MagicMock()
        fake_model.objects.filter.side_effect = RuntimeError("db unavailable")

        with patch.dict(
            "sys.modules",
            {
                "ee.usage.models.retention_policy": SimpleNamespace(
                    OrganizationRetentionPolicy=fake_model
                )
            },
        ):
            assert log_ingestion._gateway_log_storage_mode(org) == "off"


class TestRemoveGuardrailRule:
    """Bug 3: Remove rule deletes from rules[], checks{}, and checks[] across aliases."""

    def test_removes_rule_from_rules_list_and_keeps_others(self):
        org = SimpleNamespace(id="org-1")
        cfg = SimpleNamespace(
            guardrails={
                "rules": [
                    {
                        "name": "input-validation",
                        "enabled": True,
                        "action": "block",
                        "config": {"deny_patterns": ["forbidden-[0-9]+"]},
                    },
                    {
                        "name": "pii-detector",
                        "enabled": True,
                        "action": "block",
                        "config": {},
                    },
                ],
                "checks": {},
            }
        )

        _remove_guardrail_rule(org, cfg, "input-validation")

        assert [r["name"] for r in cfg.guardrails["rules"]] == ["pii-detector"]

    def test_removes_rule_by_catalog_alias_from_rules_list(self):
        org = SimpleNamespace(id="org-1")
        cfg = SimpleNamespace(
            guardrails={
                "rules": [
                    {"name": "pii-detector", "enabled": True, "action": "block"},
                    {"name": "futureagi-eval", "enabled": True, "action": "block"},
                ]
            }
        )

        _remove_guardrail_rule(org, cfg, "pii-detection")

        assert [r["name"] for r in cfg.guardrails["rules"]] == ["futureagi-eval"]

    def test_removes_check_from_checks_dict_by_alias(self):
        org = SimpleNamespace(id="org-1")
        cfg = SimpleNamespace(
            guardrails={
                "checks": {
                    "pii-detection": {"enabled": True, "action": "block"},
                    "prompt-injection": {"enabled": True, "action": "block"},
                }
            }
        )

        _remove_guardrail_rule(org, cfg, "pii-detector")

        assert list(cfg.guardrails["checks"].keys()) == ["prompt-injection"]

    def test_removes_check_from_checks_list_and_updates_global_policy(self):
        org = SimpleNamespace(id="org-1")
        policy = MagicMock()
        policy.checks = [
            {"name": "pii-detector", "enabled": True, "action": "block"},
            {"name": "input-validation", "enabled": True, "action": "block"},
        ]
        cfg = SimpleNamespace(
            guardrails={
                "enabled": True,
                "checks": [
                    {"name": "pii-detector", "enabled": True, "action": "block"},
                    {"name": "input-validation", "enabled": True, "action": "block"},
                ],
            }
        )

        with patch(
            "agentcc.models.guardrail_policy.AgentccGuardrailPolicy.no_workspace_objects"
        ) as mgr:
            mgr.select_for_update.return_value.filter.return_value = [policy]
            _remove_guardrail_rule(org, cfg, "pii-detection")

        assert [c["name"] for c in cfg.guardrails["checks"]] == ["input-validation"]
        assert [c["name"] for c in policy.checks] == ["input-validation"]
        policy.save.assert_called_once_with(update_fields=["checks", "updated_at"])

    def test_raises_not_found_when_rule_absent_never_fakes_removal(self):
        org = SimpleNamespace(id="org-1")
        cfg = SimpleNamespace(
            guardrails={
                "rules": [{"name": "pii-detector", "enabled": True, "action": "block"}],
                "checks": [],
            }
        )

        with pytest.raises(_GuardrailRuleNotFound):
            _remove_guardrail_rule(org, cfg, "futureagi-eval")

        # Existing rule remains untouched
        assert [r["name"] for r in cfg.guardrails["rules"]] == ["pii-detector"]

    def test_view_remove_guardrail_returns_404_when_missing_and_200_when_removed(self):
        view = AgentccGatewayViewSet()
        org = Organization(id=uuid.uuid4(), name="Guardrail Test Org")
        view._current_org = MagicMock(return_value=org)
        factory = APIRequestFactory()

        def make_delete_req(payload):
            raw = factory.delete(
                "/agentcc/gateways/default/update-guardrail/",
                data=payload,
                format="json",
            )
            drf_req = Request(raw)
            drf_req._full_data = payload
            drf_req.user = SimpleNamespace(id="u1", is_authenticated=True)
            return drf_req

        cfg = SimpleNamespace(
            version=2,
            guardrails={"rules": [{"name": "pii-detector", "enabled": True}]},
        )

        def run_updater(_org, updater, **_kw):
            updater(cfg)
            cfg.version += 1
            return cfg, True

        view._update_org_config = MagicMock(side_effect=run_updater)

        # Missing rule -> 404 (never falsely returns removed)
        resp_missing = view.remove_guardrail(
            make_delete_req({"name": "nonexistent-rule"}), pk="default"
        )
        assert resp_missing.status_code == 404

        # Existing rule -> 200 and rule is actually gone from saved config
        resp_ok = view.remove_guardrail(
            make_delete_req({"name": "pii-detector"}), pk="default"
        )
        assert resp_ok.status_code == 200
        assert resp_ok.data["result"]["action"] == "removed"
        assert resp_ok.data["result"]["version"] == 3
        assert cfg.guardrails["rules"] == []

    def test_removes_builtin_and_partner_rules_while_preserving_policy_checks(self):
        from agentcc.views.gateway import (
            _GuardrailRuleNotFound,
            _remove_guardrail_rule,
        )

        cfg = SimpleNamespace(
            guardrails={
                "enabled": True,
                "checks": [
                    {
                        "name": "pii-detector",
                        "enabled": True,
                        "action": "block",
                        "_policy": "policy-1",
                    }
                ],
                "rules": [
                    {
                        "name": "input-validation",
                        "enabled": True,
                        "action": "block",
                        "config": {"deny_regex": ["forbidden-[0-9]+"]},
                    },
                    {
                        "name": "futureagi-eval",
                        "enabled": True,
                        "action": "block",
                        "config": {"eval_templates": ["toxicity"]},
                    },
                ],
            }
        )
        org = SimpleNamespace(id="org-1")

        _remove_guardrail_rule(org, cfg, "input-validation")
        assert [r["name"] for r in cfg.guardrails["rules"]] == ["futureagi-eval"]
        assert len(cfg.guardrails["checks"]) == 1

        _remove_guardrail_rule(org, cfg, "futureagi-eval")
        assert cfg.guardrails["rules"] == []
        assert len(cfg.guardrails["checks"]) == 1

        with pytest.raises(_GuardrailRuleNotFound):
            _remove_guardrail_rule(org, cfg, "futureagi-eval")


class TestKeyScopedPolicyPreservesOrgWideRules:
    """Bug 4: Saving or syncing key-scoped policies never wipes org-wide rules."""

    def test_with_synced_checks_preserves_org_wide_rules_when_no_global_policies(self):
        saved = {
            "pipeline_mode": "parallel",
            "fail_open": False,
            "timeout_ms": 5000,
            "rules": [
                {"name": "pii-detector", "enabled": True, "action": "block"},
                {"name": "input-validation", "enabled": True, "action": "block"},
                {"name": "injection-detector", "enabled": True, "action": "block"},
            ],
            "checks": {},
        }

        merged = guardrail_sync._with_synced_checks(saved, {})

        assert [r["name"] for r in merged["rules"]] == [
            "pii-detector",
            "input-validation",
            "injection-detector",
        ]
        assert merged["pipeline_mode"] == "parallel"
        assert merged["timeout_ms"] == 5000

    def test_with_synced_checks_preserves_direct_non_policy_dict_checks(self):
        saved = {
            "checks": {
                "pii-detection": {"enabled": True, "action": "block"},
                "prompt-injection": {
                    "enabled": True,
                    "action": "block",
                    "_policy": "pol-123",
                },
            }
        }

        merged = guardrail_sync._with_synced_checks(saved, {})

        assert list(merged["checks"].keys()) == ["pii-detection"]

    def test_transform_guardrails_combines_org_rules_and_global_policy_checks(self):
        guardrails = {
            "rules": [
                {"name": "input-validation", "enabled": True, "action": "block"},
            ],
            "checks": [
                {"name": "pii-detector", "enabled": True, "action": "block"},
            ],
        }

        transformed = config_push._transform_guardrails(guardrails)

        assert "input-validation" in transformed["checks"]
        assert "pii-detection" in transformed["checks"]

    def test_save_and_push_key_scoped_policy_skips_global_sync(self):
        view = AgentccGuardrailPolicyViewSet()
        org = SimpleNamespace(id="org-1")
        active_cfg = SimpleNamespace(
            version=6,
            guardrails={
                "rules": [
                    {"name": "pii-detector", "enabled": True, "action": "block"},
                    {"name": "input-validation", "enabled": True, "action": "block"},
                ]
            },
            refresh_from_db=MagicMock(),
        )
        key_policy = SimpleNamespace(id="kp-1", scope="key", applied_keys=["k1"])

        with (
            patch(
                "agentcc.views.guardrail_policy.transaction.atomic",
                return_value=MagicMock(
                    __enter__=MagicMock(return_value=None),
                    __exit__=MagicMock(return_value=False),
                ),
            ),
            patch("agentcc.views.guardrail_policy.lock_org_payload"),
            patch(
                "agentcc.views.guardrail_policy.get_or_create_org_config",
                return_value=active_cfg,
            ),
            patch(
                "agentcc.views.guardrail_policy.sync_guardrail_policies"
            ) as sync_mock,
            patch("agentcc.views.guardrail_policy.validate_org_config"),
            patch(
                "agentcc.views.guardrail_policy.push_active_org_config",
                return_value=(True, 6),
            ),
        ):
            policy, synced = view._save_and_push(
                org, None, lambda: key_policy, old_scope=None, new_scope="key"
            )

        assert policy is key_policy
        assert synced is True
        sync_mock.assert_not_called()
        assert [r["name"] for r in active_cfg.guardrails["rules"]] == [
            "pii-detector",
            "input-validation",
        ]


class TestFutureAgiEvalEmptyBaseUrlLoopback:
    """OME-1802: Empty base_url and localhost/127.0.0.1 align to operator FI_BASE_URL."""

    def test_empty_base_url_uses_fi_base_url_and_injects_org_keys(self, monkeypatch):
        monkeypatch.setenv("FI_BASE_URL", "http://127.0.0.1:8000")
        checks = {
            "futureagi-eval": {
                "enabled": True,
                "action": "block",
                "config": {"provider": "futureagi", "base_url": "", "eval_id": "1"},
            }
        }
        fake_key = SimpleNamespace(api_key="fi-ak", secret_key="fi-sk")

        with (
            patch.object(
                config_push.django_settings, "BASE_URL", "http://localhost:8000"
            ),
            patch("accounts.models.user.OrgApiKey.no_workspace_objects") as key_mgr,
        ):
            key_mgr.filter.return_value.first.return_value = fake_key
            config_push._inject_fi_credentials(checks, "org-1")

        cfg = checks["futureagi-eval"]["config"]
        assert cfg["base_url"] == "http://127.0.0.1:8000"
        assert cfg["api_key"] == "fi-ak"
        assert cfg["secret_key"] == "fi-sk"

    def test_localhost_base_url_matches_127_0_0_1_fi_base_url(self, monkeypatch):
        monkeypatch.setenv("FI_BASE_URL", "http://127.0.0.1:8000")
        assert config_push._urls_match_local(
            "http://localhost:8000", "http://127.0.0.1:8000"
        )
        assert not config_push._urls_match_local(
            "http://localhost:8000", "http://127.0.0.1:9000"
        )
        assert not config_push._urls_match_local(
            "https://api.futureagi.com", "http://127.0.0.1:8000"
        )
