"""
Tests for config_push._transform_guardrails — Django org-config -> gateway
tenant-config translation.
"""

import json
import uuid
from copy import deepcopy
from unittest.mock import patch

import pytest

from accounts.models.user import OrgApiKey
from agentcc.models import AgentccGuardrailPolicy, AgentccOrgConfig
from agentcc.services.config_push import (
    _build_key_policy,
    _build_payload,
    _inject_fi_credentials,
    _transform_guardrails,
)

FI_CHECK = "futureagi-eval"
PLATFORM_URL = "https://platform.example.test"
SYSTEM_API_KEY = "synthetic-system-api-key"
SYSTEM_SECRET_KEY = "synthetic-system-secret-key"
SHAPES = ("rules", "checks-map", "checks-list")
PLATFORM_VALUES = {
    "call_type": "protect",
    "base_url": PLATFORM_URL,
    "api_key": SYSTEM_API_KEY,
    "secret_key": SYSTEM_SECRET_KEY,
}


class TestTransformGuardrailsProviderDefaults:
    """Provider auto-fill must apply the same way regardless of whether the
    frontend saved guardrails as a `checks` dict or a `rules` list."""

    def test_rules_list_injects_provider_default(self):
        guardrails_data = {
            "rules": [
                {
                    "name": "llama-guard",
                    "enabled": True,
                    "action": "block",
                    "config": {},
                },
            ],
        }

        result = _transform_guardrails(guardrails_data)

        assert result["checks"]["llama-guard"]["config"]["provider"] == "llama_guard"

    def test_checks_dict_injects_provider_default(self):
        guardrails_data = {
            "checks": {
                "llama-guard": {"enabled": True, "action": "block", "config": {}},
            },
        }

        result = _transform_guardrails(guardrails_data)

        assert result["checks"]["llama-guard"]["config"]["provider"] == "llama_guard"

    def test_checks_dict_injects_provider_default_when_config_missing(self):
        guardrails_data = {
            "checks": {
                "presidio-pii": {"enabled": True, "action": "block"},
            },
        }

        result = _transform_guardrails(guardrails_data)

        assert result["checks"]["presidio-pii"]["config"]["provider"] == "presidio"

    def test_checks_dict_does_not_override_explicit_provider(self):
        guardrails_data = {
            "checks": {
                "llama-guard": {
                    "enabled": True,
                    "action": "block",
                    "config": {"provider": "custom_override"},
                },
            },
        }

        result = _transform_guardrails(guardrails_data)

        assert (
            result["checks"]["llama-guard"]["config"]["provider"] == "custom_override"
        )

    def test_checks_dict_leaves_non_provider_rules_untouched(self):
        guardrails_data = {
            "checks": {
                "content-moderation": {
                    "enabled": True,
                    "action": "block",
                    "config": {},
                },
            },
        }

        result = _transform_guardrails(guardrails_data)

        assert "provider" not in result["checks"]["content-moderation"]["config"]

    @pytest.mark.parametrize(
        ("name", "provider"),
        [
            ("futureagi-eval", "futureagi"),
            ("llama-guard", "llama_guard"),
            ("azure-content-safety", "azure_content_safety"),
            ("presidio-pii", "presidio"),
            ("lakera-guard", "lakera"),
            ("bedrock-guardrails", "bedrock_guardrails"),
            ("hiddenlayer-guard", "hiddenlayer"),
            ("aporia-guard", "aporia"),
            ("pangea-guard", "pangea"),
            ("dynamoai-guard", "dynamoai"),
            ("enkrypt-guard", "enkrypt"),
            ("ibm-ai-detector", "ibm_ai"),
            ("grayswan-guard", "grayswan"),
            ("lasso-guard", "lasso"),
            ("crowdstrike-aidr", "crowdstrike"),
            ("zscaler-guard", "zscaler"),
            ("tool-permissions", "tool_permissions"),
            ("mcp-security", "mcp_security"),
        ],
    )
    @pytest.mark.parametrize("shape", ["rules", "checks-list", "checks-dict"])
    def test_provider_defaults_match_across_input_shapes(self, name, provider, shape):
        check = {"enabled": True, "action": "block", "config": {}}
        if shape == "checks-dict":
            guardrails_data = {"checks": {name: check}}
        else:
            key = "rules" if shape == "rules" else "checks"
            guardrails_data = {key: [{"name": name, **check}]}
        original = deepcopy(guardrails_data)

        result = _transform_guardrails(guardrails_data)

        assert result["checks"][name]["config"]["provider"] == provider
        assert guardrails_data == original

    @pytest.mark.parametrize("config", [None, [], "invalid", 0])
    def test_checks_dict_initializes_non_dict_config(self, config):
        guardrails_data = {
            "checks": {"presidio-pii": {"enabled": True, "config": config}},
        }
        original = deepcopy(guardrails_data)

        result = _transform_guardrails(guardrails_data)

        assert result["checks"]["presidio-pii"]["config"] == {"provider": "presidio"}
        assert guardrails_data == original

    def test_checks_dict_normalizes_eval_ids_without_mutating_input(self):
        guardrails_data = {
            "checks": {
                "futureagi-eval": {
                    "enabled": False,
                    "action": "log",
                    "_display_name": "Synthetic evaluation",
                    "config": {"eval_ids": [76, None, "", 15]},
                },
            },
            "fail_open": False,
        }
        original = deepcopy(guardrails_data)

        result = _transform_guardrails(guardrails_data)

        assert result == {
            "checks": {
                "futureagi-eval": {
                    "enabled": False,
                    "action": "log",
                    "config": {
                        "provider": "futureagi",
                        "eval_ids": ["76", "15"],
                        "eval_id": "76",
                    },
                },
            },
            # A team test's expected value changes (release-lead 11-14): a
            # pipeline mode the organization never saved is not pushed.
            "fail_open": False,
        }
        assert guardrails_data == original
        assert _transform_guardrails(result) == result

    @patch("agentcc.services.config_push._assemble_providers", return_value={})
    def test_provider_default_survives_gateway_contract(self, _mock_providers):
        config = AgentccOrgConfig(
            guardrails={
                "checks": {
                    "llama-guard": {
                        "enabled": True,
                        "action": "block",
                        "config": {"model": "synthetic-guard-model"},
                    },
                },
            },
        )
        original = deepcopy(config.guardrails)

        payload = _build_payload("synthetic-org", config)

        check = payload["guardrails"]["checks"]["llama-guard"]
        assert check["enabled"] is True
        assert check["action"] == "block"
        assert check["config"] == {
            "provider": "llama_guard",
            "model": "synthetic-guard-model",
        }
        assert config.guardrails == original


@pytest.fixture
def system_key(db, settings, organization):
    settings.BASE_URL = PLATFORM_URL
    return OrgApiKey.no_workspace_objects.create(
        name="Synthetic system key",
        organization=organization,
        type="system",
        enabled=True,
        api_key=SYSTEM_API_KEY,
        secret_key=SYSTEM_SECRET_KEY,
    )


def _fi_guardrails(shape, config):
    check = {"enabled": True, "action": "block", "config": config}
    if shape == "checks-map":
        return {"checks": {FI_CHECK: check}}
    key = "rules" if shape == "rules" else "checks"
    return {key: [{"name": FI_CHECK, **check}]}


def _pushed_fi_config(organization, shape, config):
    org_config = AgentccOrgConfig(
        organization=organization, guardrails=_fi_guardrails(shape, config)
    )
    payload = _build_payload(str(organization.id), org_config)
    return payload, payload["guardrails"]["checks"][FI_CHECK]["config"]


def _has_platform_key(payload):
    text = json.dumps(payload)
    return SYSTEM_API_KEY in text or SYSTEM_SECRET_KEY in text


class TestFutureAgiCredentialProviderScope:
    """Platform credentials and defaults go only to a Future AGI check."""

    @pytest.mark.parametrize("shape", SHAPES)
    def test_other_provider_without_base_url_is_left_unchanged(
        self, organization, system_key, shape
    ):
        payload, cfg = _pushed_fi_config(organization, shape, {"provider": "lakera"})

        assert cfg == {"provider": "lakera"}
        assert not _has_platform_key(payload)

    @pytest.mark.parametrize("shape", SHAPES)
    def test_other_provider_with_platform_base_url_gets_no_platform_key(
        self, organization, system_key, shape
    ):
        config = {"provider": "lakera", "base_url": PLATFORM_URL}

        payload, cfg = _pushed_fi_config(organization, shape, config)

        assert cfg == {"provider": "lakera", "base_url": PLATFORM_URL}
        assert not _has_platform_key(payload)

    @pytest.mark.parametrize("shape", SHAPES)
    def test_other_provider_keeps_its_own_key(self, organization, system_key, shape):
        config = {"provider": "lakera", "api_key": "synthetic-lakera-key"}

        payload, cfg = _pushed_fi_config(organization, shape, config)

        assert cfg == {"provider": "lakera", "api_key": "synthetic-lakera-key"}
        assert not _has_platform_key(payload)

    def test_key_policy_other_provider_is_left_unchanged(
        self, organization, system_key
    ):
        policy = AgentccGuardrailPolicy(
            id=uuid.uuid4(),
            organization_id=organization.id,
            name="synthetic-key-policy",
            mode="enforce",
            priority=100,
            scope="key",
            applied_keys=[],
            checks=[
                {
                    "name": FI_CHECK,
                    "enabled": True,
                    "action": "block",
                    "config": {"provider": "lakera"},
                },
            ],
            runs_on_gateway=True,
        )

        entry = _build_key_policy(str(organization.id), policy, ["synthetic-key"])

        assert entry["checks"][FI_CHECK]["config"] == {"provider": "lakera"}
        assert not _has_platform_key(entry)

    @pytest.mark.parametrize("shape", SHAPES)
    def test_check_without_provider_gets_platform_values(
        self, organization, system_key, shape
    ):
        _, cfg = _pushed_fi_config(organization, shape, {})

        assert cfg == {"provider": "futureagi", **PLATFORM_VALUES}

    @pytest.mark.parametrize("shape", SHAPES)
    def test_explicit_futureagi_provider_gets_platform_values(
        self, organization, system_key, shape
    ):
        _, cfg = _pushed_fi_config(organization, shape, {"provider": "futureagi"})

        assert cfg == {"provider": "futureagi", **PLATFORM_VALUES}

    @pytest.mark.parametrize("shape", SHAPES)
    def test_empty_provider_gets_platform_values(self, organization, system_key, shape):
        _, cfg = _pushed_fi_config(organization, shape, {"provider": ""})

        assert cfg == {"provider": "", **PLATFORM_VALUES}

    def test_absent_provider_gets_platform_values(self, organization, system_key):
        checks = {FI_CHECK: {"enabled": True, "config": {}}}

        _inject_fi_credentials(checks, str(organization.id))

        assert checks[FI_CHECK]["config"] == PLATFORM_VALUES
