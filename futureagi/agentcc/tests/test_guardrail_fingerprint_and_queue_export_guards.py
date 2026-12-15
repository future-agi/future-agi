"""Regression tests for guardrail credential destination fingerprinting
and annotation queue export validation/row-limit lookup handling."""

from __future__ import annotations

from unittest.mock import patch
from uuid import uuid4

import pytest

from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from agentcc.guardrail_settings import (
    DESTINATION_FINGERPRINT_KEY,
    destination_fingerprint,
    destination_fingerprint_matches,
)
from agentcc.models.guardrail_policy import AgentccGuardrailPolicy
from agentcc.serializers.guardrail_policy import (
    AgentccGuardrailPolicySerializer,
    _decrypt_secrets,
    _extract_secrets,
)
from agentcc.services.config_push import _inject_guardrail_credentials
from agentcc.services.outbound_settings import ENCRYPTED_SENTINEL
from integrations.services.credentials import CredentialManager


class TestGuardrailDestinationFingerprint:
    def test_extract_secrets_records_destination_fingerprint(self):
        checks = [
            {
                "name": "webhook-check",
                "config": {
                    "endpoint": "https://guard-a.example.com/check",
                    "api_key": "secret-token-a",
                },
            }
        ]
        sanitized, secrets = _extract_secrets(checks)
        assert sanitized[0]["config"]["api_key"] == ENCRYPTED_SENTINEL
        expected_fp = destination_fingerprint(
            {"endpoint": "https://guard-a.example.com/check"}
        )
        assert secrets["webhook-check"][DESTINATION_FINGERPRINT_KEY] == expected_fp
        assert destination_fingerprint_matches(
            {"endpoint": "https://guard-a.example.com/check"},
            secrets["webhook-check"],
        )
        assert not destination_fingerprint_matches(
            {"endpoint": "https://guard-b.example.com/check"},
            secrets["webhook-check"],
        )

    @pytest.mark.django_db
    def test_inject_refuses_credential_when_encrypted_fingerprint_mismatches_stored_row(
        self,
    ):
        org = Organization.objects.create(name=f"GuardOrg-{uuid4().hex[:8]}")
        ws = Workspace.objects.create(
            name=f"GuardWS-{uuid4().hex[:8]}", organization=org
        )
        # Simulate a row whose plaintext endpoint was moved to guard-b while
        # encrypted_check_configs still holds the fingerprint for guard-a.
        stale_fp = destination_fingerprint(
            {"endpoint": "https://guard-a.example.com/check"}
        )
        policy = AgentccGuardrailPolicy.no_workspace_objects.create(
            organization=org,
            workspace=ws,
            name="moved-policy",
            checks=[
                {
                    "name": "webhook-check",
                    "config": {
                        "endpoint": "https://guard-b.example.com/check",
                        "api_key": ENCRYPTED_SENTINEL,
                    },
                }
            ],
            encrypted_check_configs=CredentialManager.encrypt(
                {
                    "webhook-check": {
                        "api_key": "secret-for-a",
                        DESTINATION_FINGERPRINT_KEY: stale_fp,
                    }
                }
            ),
        )
        guardrails = {
            "checks": [
                {
                    "name": "webhook-check",
                    "_policy": str(policy.id),
                    "config": {
                        "endpoint": "https://guard-b.example.com/check",
                        "api_key": ENCRYPTED_SENTINEL,
                    },
                },
                {
                    "name": "unlinked-check",
                    "config": {
                        "endpoint": "https://other.example.com/check",
                        "api_key": ENCRYPTED_SENTINEL,
                    },
                },
            ]
        }

        _inject_guardrail_credentials(org, guardrails)
        assert "api_key" not in guardrails["checks"][0]["config"]
        assert "api_key" not in guardrails["checks"][1]["config"]

    @pytest.mark.django_db
    def test_policy_edit_drops_secret_when_saved_side_has_repeated_check_name(self):
        org = Organization.objects.create(name=f"GuardDupOrg-{uuid4().hex[:8]}")
        ws = Workspace.objects.create(
            name=f"GuardDupWS-{uuid4().hex[:8]}", organization=org
        )
        fp = destination_fingerprint({"endpoint": "https://guard-a.example.com/check"})
        policy = AgentccGuardrailPolicy.no_workspace_objects.create(
            organization=org,
            workspace=ws,
            name="dup-policy",
            checks=[
                {
                    "name": "webhook-check",
                    "config": {
                        "endpoint": "https://guard-a.example.com/check",
                        "api_key": ENCRYPTED_SENTINEL,
                    },
                },
                {
                    "name": "webhook-check",
                    "config": {
                        "endpoint": "https://guard-a.example.com/check",
                        "api_key": ENCRYPTED_SENTINEL,
                    },
                },
            ],
            encrypted_check_configs=CredentialManager.encrypt(
                {
                    "webhook-check": {
                        "api_key": "secret-a",
                        DESTINATION_FINGERPRINT_KEY: fp,
                    }
                }
            ),
        )
        serializer = AgentccGuardrailPolicySerializer(
            policy,
            data={
                "checks": [
                    {
                        "name": "webhook-check",
                        "config": {
                            "endpoint": "https://guard-a.example.com/check",
                            "api_key": ENCRYPTED_SENTINEL,
                        },
                    }
                ]
            },
            partial=True,
        )
        with patch(
            "agentcc.serializers.guardrail_policy.guardrail_settings_error",
            return_value=None,
        ):
            assert serializer.is_valid(), serializer.errors
            updated = serializer.save()

        assert _decrypt_secrets(updated.encrypted_check_configs) == {}
