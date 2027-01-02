"""Tests for webhook header/URL masking, guardrail-policy masking & control-char refusal, and keyPolicies alias masking/restore."""

import json

import pytest
from rest_framework import serializers

from agentcc.guardrail_config_validation import (
    mask_guardrail_config_secrets,
    mask_policy_check_secrets,
    restore_guardrail_config_secrets,
)
from agentcc.models.guardrail_policy import AgentccGuardrailPolicy
from agentcc.models.webhook import AgentccWebhook
from agentcc.serializers.guardrail_policy import AgentccGuardrailPolicySerializer
from agentcc.serializers.webhook import AgentccWebhookSerializer
from agentcc.services.outbound_settings import ENCRYPTED_SENTINEL
from agentcc.services.secret_mask import MASKED_SECRET
from agentcc.services.webhook_credential_access import read_delivery_material


@pytest.mark.django_db
class TestWebhookHeaderAndUrlMasking:
    def test_webhook_read_masks_headers_and_url_credentials(self, organization):
        webhook = AgentccWebhook.no_workspace_objects.create(
            organization=organization,
            name="masked-hook",
            url="https://hook.example.com/in?token=secret-url-token-1",
            events=["budget.exceeded"],
            headers={
                "Authorization": "Bearer secret-header-token-1",
                "X-Custom": "secret-custom-1",
            },
        )

        data = AgentccWebhookSerializer(webhook).data
        serialized = json.dumps(data, default=str)

        assert data["headers"] == {
            "Authorization": MASKED_SECRET,
            "X-Custom": MASKED_SECRET,
        }
        assert "secret-header-token-1" not in serialized
        assert "secret-custom-1" not in serialized
        assert "secret-url-token-1" not in serialized
        assert ENCRYPTED_SENTINEL in data["url"]

    def test_webhook_update_restores_masked_headers_and_url_when_unchanged(
        self, organization, monkeypatch
    ):
        monkeypatch.setattr(
            "agentcc.serializers.webhook.ensure_public_http_url",
            lambda url, _msg, **_kwargs: url,
        )
        webhook = AgentccWebhook.no_workspace_objects.create(
            organization=organization,
            name="keep-hook",
            url="https://hook.example.com/in?token=secret-url-token-2",
            events=["budget.exceeded"],
            headers={"Authorization": "Bearer secret-header-token-2"},
        )
        read = AgentccWebhookSerializer(webhook).data

        serializer = AgentccWebhookSerializer(
            webhook,
            data={
                "name": "keep-hook-renamed",
                "url": read["url"],
                "headers": read["headers"],
            },
            partial=True,
        )
        assert serializer.is_valid(), serializer.errors
        updated = serializer.save()

        assert updated.url == "https://hook.example.com/in?token=secret-url-token-2"
        assert read_delivery_material(updated).headers == {
            "Authorization": "Bearer secret-header-token-2"
        }
        updated.refresh_from_db()
        assert updated.headers == {}

    def test_webhook_update_refuses_masked_headers_when_url_changes(
        self, organization, monkeypatch
    ):
        monkeypatch.setattr(
            "agentcc.serializers.webhook.ensure_public_http_url",
            lambda url, _msg, **_kwargs: url,
        )
        webhook = AgentccWebhook.no_workspace_objects.create(
            organization=organization,
            name="move-hook",
            url="https://hook.example.com/original",
            events=["budget.exceeded"],
            headers={"Authorization": "Bearer secret-header-token-3"},
        )
        read = AgentccWebhookSerializer(webhook).data

        serializer = AgentccWebhookSerializer(
            webhook,
            data={
                "url": "https://other.example.com/target",
                "headers": read["headers"],
            },
            partial=True,
        )
        assert not serializer.is_valid()
        assert "headers" in serializer.errors
        assert "secret-header-token-3" not in json.dumps(serializer.errors)

    def test_webhook_refuses_placeholder_on_create_and_control_chars_in_headers(
        self, organization, monkeypatch
    ):
        monkeypatch.setattr(
            "agentcc.serializers.webhook.ensure_public_http_url",
            lambda url, _msg, **_kwargs: url,
        )
        placeholder_ser = AgentccWebhookSerializer(
            data={
                "name": "bad-create",
                "url": "https://hook.example.com/new",
                "events": ["budget.exceeded"],
                "headers": {"Authorization": MASKED_SECRET},
            }
        )
        assert not placeholder_ser.is_valid()
        assert "headers" in placeholder_ser.errors

        ctrl_ser = AgentccWebhookSerializer(
            data={
                "name": "ctrl-create",
                "url": "https://hook.example.com/new",
                "events": ["budget.exceeded"],
                "headers": {"X-Custom": "bad\nvalue"},
            }
        )
        assert not ctrl_ser.is_valid()
        assert "headers" in ctrl_ser.errors


@pytest.mark.django_db
class TestGuardrailPolicyMaskingAndControlChars:
    def test_guardrail_policy_read_masks_secrets_headers_and_url_tokens(
        self, organization
    ):
        policy = AgentccGuardrailPolicy.no_workspace_objects.create(
            organization=organization,
            name="masked-policy",
            checks=[
                {
                    "name": "custom-hook",
                    "enabled": True,
                    "config": {
                        "api_key": "secret-gr-key-1",
                        "endpoint": "https://guard.example.com/check?token=secret-gr-url-1",
                        "headers": {"X-Auth": "secret-gr-hdr-1"},
                    },
                }
            ],
        )

        data = AgentccGuardrailPolicySerializer(policy).data
        serialized = json.dumps(data, default=str)

        assert "secret-gr-key-1" not in serialized
        assert "secret-gr-url-1" not in serialized
        assert "secret-gr-hdr-1" not in serialized
        cfg = data["checks"][0]["config"]
        assert cfg["api_key"] == ENCRYPTED_SENTINEL
        assert cfg["headers"] == {"X-Auth": ENCRYPTED_SENTINEL}
        assert ENCRYPTED_SENTINEL in cfg["endpoint"]

    def test_guardrail_policy_update_refuses_control_chars_before_restore(
        self, organization
    ):
        policy = AgentccGuardrailPolicy.no_workspace_objects.create(
            organization=organization,
            name="ctrl-policy",
            checks=[
                {
                    "name": "custom-hook",
                    "enabled": True,
                    "config": {"api_key": "secret-gr-key-2"},
                }
            ],
        )

        serializer = AgentccGuardrailPolicySerializer(policy)
        with pytest.raises(serializers.ValidationError) as exc_info:
            serializer.update(
                policy,
                {
                    "checks": [
                        {
                            "name": "custom-hook",
                            "enabled": True,
                            "config": {
                                "api_key": MASKED_SECRET,
                                "note": "bad\x00value",
                            },
                        }
                    ]
                },
            )
        assert "checks" in exc_info.value.detail
        assert "secret-gr-key-2" not in json.dumps(exc_info.value.detail)


class TestKeyPoliciesAliasMaskingAndRestore:
    def test_key_policies_camel_case_alias_masks_and_restores(self):
        stored = {
            "keyPolicies": [
                {
                    "id": "kp-1",
                    "checks": {
                        "custom-hook": {
                            "enabled": True,
                            "config": {
                                "api_key": "secret-kp-key-1",
                                "endpoint": "https://guard.example.com/v1?api_key=secret-kp-url-1",
                                "headers": {"X-Key": "secret-kp-hdr-1"},
                            },
                        }
                    },
                }
            ]
        }

        masked = mask_guardrail_config_secrets(stored)
        serialized = json.dumps(masked)
        assert "secret-kp-key-1" not in serialized
        assert "secret-kp-url-1" not in serialized
        assert "secret-kp-hdr-1" not in serialized

        unresolved = restore_guardrail_config_secrets(masked, stored)
        assert unresolved == []
        cfg = masked["keyPolicies"][0]["checks"]["custom-hook"]["config"]
        assert cfg["api_key"] == "secret-kp-key-1"
        assert cfg["endpoint"] == "https://guard.example.com/v1?api_key=secret-kp-url-1"
        assert cfg["headers"] == {"X-Key": "secret-kp-hdr-1"}

    def test_key_policies_cross_alias_restore_from_snake_to_camel(self):
        stored_snake = {
            "key_policies": [
                {
                    "id": "kp-2",
                    "checks": {
                        "custom-hook": {
                            "enabled": True,
                            "config": {"api_key": "secret-kp-cross-1"},
                        }
                    },
                }
            ]
        }
        incoming_camel = {
            "keyPolicies": [
                {
                    "id": "kp-2",
                    "checks": {
                        "custom-hook": {
                            "enabled": True,
                            "config": {"api_key": ENCRYPTED_SENTINEL},
                        }
                    },
                }
            ]
        }

        unresolved = restore_guardrail_config_secrets(incoming_camel, stored_snake)
        assert unresolved == []
        assert (
            incoming_camel["keyPolicies"][0]["checks"]["custom-hook"]["config"][
                "api_key"
            ]
            == "secret-kp-cross-1"
        )

    def test_mask_policy_check_secrets_masks_headers_and_urls(self):
        checks = [
            {
                "name": "custom-hook",
                "config": {
                    "endpoint": "https://guard.example.com/run?token=secret-check-url",
                    "headers": {"Authorization": "Bearer secret-check-hdr"},
                },
            }
        ]
        masked = mask_policy_check_secrets(checks)
        assert "secret-check-url" not in json.dumps(masked)
        assert "secret-check-hdr" not in json.dumps(masked)
        assert masked[0]["config"]["headers"] == {"Authorization": ENCRYPTED_SENTINEL}
