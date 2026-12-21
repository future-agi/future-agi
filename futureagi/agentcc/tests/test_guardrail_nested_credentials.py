"""Tests for nested and name-matched guardrail credentials across edits and config push."""

import socket

import pytest

from agentcc.models.guardrail_policy import AgentccGuardrailPolicy
from agentcc.serializers.guardrail_policy import (
    AgentccGuardrailPolicySerializer,
    _decrypt_secrets,
)
from agentcc.services import outbound_settings
from agentcc.services.config_push import _inject_guardrail_credentials
from agentcc.services.outbound_settings import ENCRYPTED_SENTINEL


@pytest.mark.django_db
class TestNestedAndNameMatchedGuardrailCredentials:
    def test_nested_and_provider_api_key_survive_unrelated_edit_and_restore_on_push(
        self, organization, monkeypatch
    ):
        monkeypatch.setattr(
            outbound_settings,
            "getaddrinfo",
            lambda host, port, *a, **kw: [
                (
                    socket.AF_INET,
                    socket.SOCK_STREAM,
                    6,
                    "",
                    ("93.184.216.34", port or 443),
                )
            ],
        )
        nested_secret = "nested-guardrail-secret-001"
        provider_secret = "provider-api-key-secret-002"
        initial_checks = [
            {
                "name": "custom_guard",
                "type": "webhook",
                "config": {
                    "endpoint": "https://guard.example.com/check",
                    "provider_api_key": provider_secret,
                    "auth": {
                        "api_key": nested_secret,
                        "mode": "bearer",
                    },
                    "timeout_ms": 1500,
                },
            }
        ]

        serializer = AgentccGuardrailPolicySerializer(
            data={
                "name": "nested-cred-policy",
                "description": "initial",
                "checks": initial_checks,
            },
            context={"organization": organization},
        )
        assert serializer.is_valid(), serializer.errors
        policy = serializer.save(organization=organization)

        # Stored checks hold sentinel at both top-level name-matched key and nested key.
        stored_cfg = policy.checks[0]["config"]
        assert stored_cfg["provider_api_key"] == ENCRYPTED_SENTINEL
        assert stored_cfg["auth"]["api_key"] == ENCRYPTED_SENTINEL
        assert stored_cfg["auth"]["mode"] == "bearer"

        decrypted = _decrypt_secrets(policy.encrypted_check_configs)
        assert decrypted["custom_guard"]["provider_api_key"] == provider_secret
        assert decrypted["custom_guard"]["auth.api_key"] == nested_secret

        # Unrelated edit leaves masked sentinels untouched; both credentials must be kept.
        edited_checks = [
            {
                "name": "custom_guard",
                "type": "webhook",
                "config": {
                    "endpoint": "https://guard.example.com/check",
                    "provider_api_key": ENCRYPTED_SENTINEL,
                    "auth": {
                        "api_key": ENCRYPTED_SENTINEL,
                        "mode": "bearer",
                    },
                    "timeout_ms": 2500,
                },
            }
        ]
        update_serializer = AgentccGuardrailPolicySerializer(
            instance=policy,
            data={"description": "updated description", "checks": edited_checks},
            partial=True,
            context={"organization": organization},
        )
        assert update_serializer.is_valid(), update_serializer.errors
        policy = update_serializer.save()

        decrypted_after = _decrypt_secrets(policy.encrypted_check_configs)
        assert decrypted_after["custom_guard"]["provider_api_key"] == provider_secret
        assert decrypted_after["custom_guard"]["auth.api_key"] == nested_secret

        # Config push restores real stored values at every depth, never the sentinel.
        pushed_checks = [
            {
                "name": "custom_guard",
                "_policy": str(policy.id),
                "config": {
                    "endpoint": "https://guard.example.com/check",
                    "provider_api_key": ENCRYPTED_SENTINEL,
                    "auth": {
                        "api_key": ENCRYPTED_SENTINEL,
                        "mode": "bearer",
                    },
                    "timeout_ms": 2500,
                },
            }
        ]
        _inject_guardrail_credentials(
            pushed_checks,
            organization.id,
            policies=AgentccGuardrailPolicy.objects.filter(id=policy.id),
        )
        pushed_cfg = pushed_checks[0]["config"]
        assert pushed_cfg["provider_api_key"] == provider_secret
        assert pushed_cfg["auth"]["api_key"] == nested_secret
        assert ENCRYPTED_SENTINEL not in str(pushed_cfg)
