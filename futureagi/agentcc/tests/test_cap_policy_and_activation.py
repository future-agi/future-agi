"""Live-DB tests for admission cap activation, policy validation, CAS revisions, and contract field."""

from __future__ import annotations

from unittest.mock import patch

import pytest

from accounts.models.organization import Organization
from agentcc.models import (
    AgentccCapActivation,
    AgentccCapPolicyRevision,
    AgentccOrgConfig,
)
from agentcc.serializers.cap_contract import AdmissionCapsPatchField
from agentcc.services.cap_activation import cap_accounting, stamp_cap_activation
from agentcc.services.cap_policy import (
    CapPolicyRejected,
    validate_cap_input_numbers,
    validate_cap_policy,
)
from agentcc.services.cap_revision import (
    CapPolicyRevisionConflict,
    cap_patch_under_lock,
)
from agentcc.services.config_push import OrgConfigRejected
from agentcc.services.gateway_client import GatewayClient


def _valid_cap_payload(*, limit: float = 25.0) -> dict[str, object]:
    return {
        "budgets": {
            "enabled": True,
            "admission_caps_enabled": True,
            "fail_mode": "closed",
            "no_max_tokens": "clamp",
            "agents": {
                "worker-1": {
                    "limit": limit,
                    "period": "daily",
                    "hard": True,
                    "action": "block",
                }
            },
            "key_ids": {
                "key-1": {
                    "limit": limit,
                    "period": "daily",
                    "hard": True,
                    "action": "block",
                }
            },
        },
        "routing": {
            "agents": {
                "key_bindings": {"key-1": "worker-1"},
                "max_run_usd": 10.0,
            }
        },
    }


@pytest.mark.django_db
class TestCapActivationAndRevision:
    def test_stamp_cap_activation_advances_revision_and_preserves_first_activation(
        self,
    ):
        org = Organization.objects.create(name="Cap Activation Org")
        config = AgentccOrgConfig.no_workspace_objects.create(
            organization=org,
            version=1,
            is_active=True,
            budgets={
                "enabled": True,
                "admission_caps_enabled": True,
                "fail_mode": "closed",
                "no_max_tokens": "clamp",
                "agents": {
                    "planner": {
                        "limit": 12.5,
                        "activated_at": "1999-01-01T00:00:00Z",
                    }
                },
            },
        )
        stamp_cap_activation(config)
        first_rev = config.budgets["policy_revision"]
        first_ts = config.budgets["agents"]["planner"]["activated_at"]
        assert first_rev == 2
        assert first_ts != "1999-01-01T00:00:00Z"
        assert AgentccCapActivation.objects.filter(
            organization=org, level="agent:planner"
        ).exists()
        assert AgentccCapPolicyRevision.objects.get(organization=org).revision == 2

        # Re-stamping advances policy revision monotonically while keeping first activated_at.
        config.budgets["agents"]["planner"]["activated_at"] = "2099-01-01T00:00:00Z"
        stamp_cap_activation(config)
        assert config.budgets["policy_revision"] == 3
        assert config.budgets["agents"]["planner"]["activated_at"] == first_ts

        summary = cap_accounting(config.budgets)
        assert summary["enabled"] is True
        assert summary["policies"]["agent:planner"]["activated_at"] == first_ts
        assert summary["policies"]["agent:planner"]["day_boundary"] == "UTC"

    def test_cap_patch_under_lock_enforces_cas_revision_and_rejects_stale_edits(self):
        org = Organization.objects.create(name="Cap CAS Org")
        config = AgentccOrgConfig.no_workspace_objects.create(
            organization=org,
            version=1,
            is_active=True,
            budgets={
                "enabled": True,
                "admission_caps_enabled": True,
                "fail_mode": "closed",
                "no_max_tokens": "clamp",
                "policy_revision": 4,
            },
            routing={"agents": {"key_bindings": {"k1": "a1"}, "max_run_usd": 5.0}},
        )
        AgentccCapPolicyRevision.objects.create(organization=org, revision=4)

        with pytest.raises(CapPolicyRevisionConflict) as exc_info:
            cap_patch_under_lock(
                config,
                {"budgets": {"admission_caps_enabled": False, "policy_revision": 3}},
                replace_sections=False,
            )
        assert exc_info.value.policy_revision == 4
        conflict_resp = exc_info.value.response()
        assert conflict_resp.status_code == 409
        assert conflict_resp.data == {
            "code": "cap_policy_revision_conflict",
            "policy_revision": 4,
        }

        with pytest.raises(OrgConfigRejected):
            cap_patch_under_lock(
                config,
                {"budgets": {"admission_caps_enabled": False, "policy_revision": -1}},
                replace_sections=False,
            )

        checked = cap_patch_under_lock(
            config,
            {"budgets": {"admission_caps_enabled": False, "policy_revision": 4}},
            replace_sections=False,
        )
        assert "policy_revision" not in checked["budgets"]
        assert checked["budgets"]["admission_caps_enabled"] is False


class TestCapPolicyValidationAndContract:
    def test_validate_cap_policy_accepts_valid_and_rejects_invalid_configs(self):
        validate_cap_policy(_valid_cap_payload())

        bad_fail_mode = _valid_cap_payload()
        bad_fail_mode["budgets"]["fail_mode"] = "open"  # type: ignore[index]
        with pytest.raises(CapPolicyRejected):
            validate_cap_policy(bad_fail_mode)

        bad_clamp = _valid_cap_payload()
        bad_clamp["budgets"]["no_max_tokens"] = "allow"  # type: ignore[index]
        with pytest.raises(CapPolicyRejected):
            validate_cap_policy(bad_clamp)

        bad_rollout = _valid_cap_payload()
        bad_rollout["routing"]["rollout"] = {  # type: ignore[index]
            "routing": {
                "agents": {
                    "key_bindings": {"key-1": "other-agent"},
                    "max_run_usd": 10.0,
                }
            }
        }
        with pytest.raises(CapPolicyRejected):
            validate_cap_policy(bad_rollout)

    def test_validate_cap_input_numbers_rejects_booleans_and_non_finite_limits(self):
        with pytest.raises(CapPolicyRejected):
            validate_cap_input_numbers(
                {
                    "admission_caps_enabled": True,
                    "agents": {"worker": {"limit": True}},
                },
                {},
            )
        with pytest.raises(CapPolicyRejected):
            validate_cap_input_numbers(
                {
                    "admission_caps_enabled": True,
                    "agents": {"worker": {"limit": float("inf")}},
                },
                {},
            )

    def test_contract_field_exposes_refusal_metadata_and_gateway_client_calls_route(
        self,
    ):
        ext = AdmissionCapsPatchField.Meta.swagger_schema_fields[
            "x-admission-cap-refusal"
        ]
        assert isinstance(ext, dict)
        props = ext["properties"]
        assert isinstance(props, dict)
        err_schema = props["error"]
        assert isinstance(err_schema, dict)
        err_props = err_schema["properties"]
        assert isinstance(err_props, dict)
        assert "metadata" in err_props
        client = GatewayClient(
            base_url="http://gateway.local:8080",
            admin_token="tok",
            admin_base_url="http://gateway.local:8081",
        )
        with patch.object(client, "_request", return_value={"levels": []}) as mock_req:
            out = client.get_cap_daily("org-123", "2026-12-17")
        assert out == {"levels": []}
        mock_req.assert_called_once_with(
            "GET",
            "/-/orgs/org-123/caps/daily",
            params={"day": "2026-12-17"},
        )
