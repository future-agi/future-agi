"""Refuse enabled futureagi guardrail checks missing eval_id / eval_ids."""

import uuid
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from agentcc.models.org_config import AgentccOrgConfig
from agentcc.serializers.guardrail_policy import AgentccGuardrailPolicySerializer
from agentcc.services import guardrail_env_refs, org_config_writer
from agentcc.services.guardrail_env_refs import (
    GuardrailEvalIdMissing,
    reject_pushed_futureagi_missing_eval_ids,
)


def _org_config(guardrails):
    return AgentccOrgConfig(
        organization_id=uuid.uuid4(),
        version=1,
        guardrails=guardrails,
    )


class TestRejectPushedFutureAGIMissingEvalIds:
    @pytest.mark.parametrize(
        "checks",
        [
            {
                "fi": {
                    "enabled": True,
                    "action": "block",
                    "config": {
                        "provider": "futureagi",
                        "api_key": "synthetic-key",
                        "secret_key": "synthetic-secret",
                    },
                }
            },
            {
                "futureagi-eval": {
                    "enabled": True,
                    "action": "block",
                    "config": {"api_key": "synthetic-key"},
                }
            },
            {
                "fi": {
                    "enabled": True,
                    "action": "block",
                    "config": {"provider": "futureagi", "eval_id": ""},
                }
            },
            {
                "fi": {
                    "enabled": True,
                    "action": "block",
                    "config": {"provider": "futureagi", "eval_ids": []},
                }
            },
            {
                "fi": {
                    "enabled": True,
                    "action": "block",
                    "config": {"provider": "futureagi", "eval_ids": ["", None]},
                }
            },
        ],
    )
    def test_refuses_enabled_futureagi_without_eval_id(self, checks):
        cfg = _org_config({"checks": checks})
        with pytest.raises(GuardrailEvalIdMissing) as exc_info:
            reject_pushed_futureagi_missing_eval_ids(cfg)

        assert exc_info.value.code == "guardrail_futureagi_eval_id_missing"

    @pytest.mark.parametrize(
        "eval_cfg",
        [
            {"eval_ids": ["76"]},
            {"eval_id": "toxicity"},
            {"eval_ids": ["", "76"]},
        ],
    )
    def test_allows_enabled_futureagi_with_eval_id(self, eval_cfg):
        cfg = _org_config(
            {
                "checks": {
                    "fi": {
                        "enabled": True,
                        "action": "block",
                        "config": {"provider": "futureagi", **eval_cfg},
                    }
                }
            }
        )
        reject_pushed_futureagi_missing_eval_ids(cfg)

    def test_allows_disabled_futureagi_without_eval_id(self):
        cfg = _org_config(
            {
                "checks": {
                    "fi": {
                        "enabled": False,
                        "action": "block",
                        "config": {"provider": "futureagi"},
                    }
                }
            }
        )
        reject_pushed_futureagi_missing_eval_ids(cfg)

    def test_allows_builtin_and_other_providers_without_eval_id(self):
        cfg = _org_config(
            {
                "checks": {
                    "pii-detection": {
                        "enabled": True,
                        "action": "block",
                        "config": {"provider": "futureagi"},
                    },
                    "lakera-guard": {
                        "enabled": True,
                        "action": "block",
                        "config": {"provider": "lakera", "api_key": "synthetic"},
                    },
                }
            }
        )
        reject_pushed_futureagi_missing_eval_ids(cfg)

    def test_allows_unchanged_active_check_but_refuses_changed_one(self):
        legacy_check = {
            "enabled": True,
            "action": "block",
            "config": {"provider": "futureagi", "api_key": "synthetic-key"},
        }
        active = _org_config({"checks": {"fi": legacy_check}})
        same = _org_config(
            {
                "checks": {
                    "fi": dict(legacy_check),
                    "pii-detection": {"enabled": True, "action": "log", "config": {}},
                }
            }
        )
        # Leaving the legacy futureagi check unchanged passes.
        reject_pushed_futureagi_missing_eval_ids(same, active=active)

        # Changing the legacy check without adding eval_id is refused.
        changed = _org_config(
            {
                "checks": {
                    "fi": {
                        "enabled": True,
                        "action": "log",
                        "config": {"provider": "futureagi", "api_key": "synthetic-key"},
                    }
                }
            }
        )
        with pytest.raises(GuardrailEvalIdMissing):
            reject_pushed_futureagi_missing_eval_ids(changed, active=active)

        # Activation (active=None) refuses it.
        with pytest.raises(GuardrailEvalIdMissing):
            reject_pushed_futureagi_missing_eval_ids(same)


class TestGuardrailPolicySerializerFutureAGIEvalId:
    def test_refuses_enabled_futureagi_policy_check_missing_eval_id(self):
        serializer = AgentccGuardrailPolicySerializer(
            data={
                "name": "fi-policy",
                "checks": [{"name": "fi", "config": {"provider": "futureagi"}}],
            }
        )
        assert not serializer.is_valid()
        assert "checks" in serializer.errors
        assert serializer.errors["checks"][0].code == "guardrail_futureagi_eval_id_missing"

    def test_refuses_default_futureagi_eval_rule_missing_eval_id(self):
        serializer = AgentccGuardrailPolicySerializer(
            data={
                "name": "fi-default-policy",
                "checks": [{"name": "futureagi-eval", "config": {}}],
            }
        )
        assert not serializer.is_valid()
        assert serializer.errors["checks"][0].code == "guardrail_futureagi_eval_id_missing"

    def test_allows_disabled_and_configured_policy_checks(self):
        disabled = AgentccGuardrailPolicySerializer(
            data={
                "name": "fi-disabled",
                "checks": [
                    {
                        "name": "fi",
                        "enabled": False,
                        "config": {"provider": "futureagi"},
                    }
                ],
            }
        )
        assert disabled.is_valid(), disabled.errors

        configured = AgentccGuardrailPolicySerializer(
            data={
                "name": "fi-valid",
                "checks": [
                    {
                        "name": "fi",
                        "config": {"provider": "futureagi", "eval_ids": ["76"]},
                    }
                ],
            }
        )
        assert configured.is_valid(), configured.errors

    def test_allows_unchanged_active_policy_check_on_update(self):
        existing_check = {
            "name": "fi",
            "enabled": True,
            "action": "block",
            "config": {"provider": "futureagi"},
        }
        instance = SimpleNamespace(checks=[existing_check])

        unchanged = AgentccGuardrailPolicySerializer(
            instance=instance,
            data={"checks": [dict(existing_check)]},
            partial=True,
        )
        assert unchanged.is_valid(), unchanged.errors

        modified = AgentccGuardrailPolicySerializer(
            instance=instance,
            data={
                "checks": [
                    {
                        "name": "fi",
                        "enabled": True,
                        "action": "log",
                        "config": {"provider": "futureagi"},
                    }
                ]
            },
            partial=True,
        )
        assert not modified.is_valid()
        assert modified.errors["checks"][0].code == "guardrail_futureagi_eval_id_missing"


class TestOrgConfigWriterWiring:
    def test_org_config_writer_imports_reject_pushed_futureagi_missing_eval_ids(self):
        assert (
            org_config_writer.reject_pushed_futureagi_missing_eval_ids
            is guardrail_env_refs.reject_pushed_futureagi_missing_eval_ids
        )
