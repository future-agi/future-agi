"""OME-2646: a check the Org config Guardrails tab built must pass the contract.

The tab used to write a top-level ``provider`` into each check. The gateway
contract (``GuardrailCheck``, ``extra="forbid"``) has no such field, so every
Save & Activate with a check turned on or configured was refused with 400.
"""

import uuid
from unittest.mock import patch

import pytest

from agentcc.models.org_config import AgentccOrgConfig
from agentcc.services.config_push import _build_payload, validate_org_config

# Checks exactly as the tab's toggle and editor built them before the fix.
TAB_BUILT_CHECKS = {
    "tool-permissions": {
        "action": "block",
        "confidence_threshold": 0.8,
        "provider": "tool_permission",
        "enabled": True,
        "config": {"validate_outputs": "true", "max_calls_per_request": 10},
    },
    "mcp-security": {
        "action": "block",
        "confidence_threshold": 0.8,
        "provider": "mcp_security",
        "enabled": True,
    },
    "lakera-guard": {
        "enabled": True,
        "action": "block",
        "confidence_threshold": 0.8,
        "provider": "lakera",
        "config": {"api_key": "test-key"},
    },
}


def _config(checks):
    return AgentccOrgConfig(
        organization_id=uuid.uuid4(),
        guardrails={"pipeline_mode": "parallel", "checks": checks},
    )


@patch("agentcc.services.config_push._load_metadata_properties", lambda *_a, **_kw: [])
@patch("agentcc.services.config_push._inject_fi_credentials")
@patch("agentcc.services.config_push._load_routing_policies", return_value=[])
@patch("agentcc.services.config_push._load_guardrail_policies", return_value=[])
@patch("agentcc.services.config_push._assemble_providers", return_value={})
class TestTabBuiltChecksPassTheContract:
    def test_accepts_checks_with_a_top_level_provider(self, *_mocks):
        validate_org_config(_config(TAB_BUILT_CHECKS))

    @pytest.mark.parametrize("name", sorted(TAB_BUILT_CHECKS))
    def test_accepts_each_check_alone(self, _providers, _policies, _routing, _fi, name):
        validate_org_config(_config({name: TAB_BUILT_CHECKS[name]}))

    def test_sends_the_check_on_with_its_config_and_no_top_level_provider(
        self, *_mocks
    ):
        config = _config(TAB_BUILT_CHECKS)
        payload = _build_payload(config.organization_id, config)
        checks = payload["guardrails"]["checks"]

        for check in checks.values():
            assert "provider" not in check
            assert check["enabled"] is True
        lakera = next(c for c in checks.values() if c["config"].get("api_key"))
        assert lakera["config"]["api_key"] == "test-key"
        assert lakera["config"]["provider"] == "lakera"
