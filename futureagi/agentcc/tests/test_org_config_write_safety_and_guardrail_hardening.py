"""Unit and integration tests for org-config write safety and guardrail hardening."""

import time
from unittest.mock import patch

import pytest
from rest_framework import serializers

from accounts.models import Organization
from agentcc.models.guardrail_policy import AgentccGuardrailPolicy
from agentcc.models.org_config import AgentccOrgConfig
from agentcc.serializers.org_config import (
    ConnectorConfigRefused,
    _domain_policy_problems,
    _go_glob,
    _is_domain_pattern,
    enforce_tools_write,
    refuse_connector_changes,
    refuse_mcp_secrets,
)
from agentcc.services.guardrail_credentials import (
    CONSOLE_GUARDRAIL_POLICY,
    GuardrailPolicyNotInOrg,
    _encrypt_new_guardrail_credentials,
    _reject_unowned_guardrail_policies,
)
from agentcc.services.guardrail_env_refs import (
    GuardrailEnvReference,
    reject_guardrail_env_references,
)
from agentcc.services.guardrail_sync import policy_guardrails
from agentcc.services.guardrail_urls import (
    BadAlertingURL,
    BadGuardrailURL,
    is_http_url,
    reject_changed_bad_alerting_urls,
    reject_changed_bad_guardrail_urls,
)
from agentcc.services.org_config_secrets import (
    ENCRYPTED_PREFIX,
    MASK_STEM,
    SecretNotKept,
    SecretOriginChanged,
    _fingerprint,
    alert_url_carries_credential,
    clear_url,
    decrypt_payload_secrets,
    encrypt_config_secrets,
    is_ciphertext,
)
from agentcc.services.org_config_writer import (
    UnknownConfigSections,
    deep_merge,
    write_config_version,
)
from agentcc.services.outbound_settings import ENCRYPTED_SENTINEL


class TestOrgConfigDomainPolicyGlobsAndRefusals:
    def test_go_glob_matches_and_rejects_patterns(self):
        pat = _go_glob("*.example.com")
        assert pat is not None
        assert pat.match("api.example.com") is not None
        assert pat.match("sub.api.example.com") is not None
        assert pat.match("example.org") is None
        assert _go_glob("[unclosed") is None
        assert _is_domain_pattern("api.example.com") is True
        assert _is_domain_pattern("*.example.com") is True
        assert _is_domain_pattern("https://example.com") is False
        assert _is_domain_pattern("bad domain") is False

    @pytest.mark.parametrize(
        ("pattern", "name", "fits"),
        [
            ("*a*b", "xaab", True),
            ("*a*b*", "ab", True),
            ("a*b", "a/b", False),
            ("*[ab]?c", "xbbxc", True),
            ("?*?", "a", False),
            # A star takes the least that lets the next piece fit, as path.Match does.
            ("*b*[*/]*", "b*]*/b]b", False),
            ("*" * 300 + "*a" * 300 + "z", "a" * 200, False),
        ],
    )
    def test_go_glob_shares_a_name_out_once(self, pattern, name, fits):
        started = time.perf_counter()
        assert (_go_glob(pattern).fullmatch(name) is not None) is fits
        assert time.perf_counter() - started < 2

    def test_domain_policy_problems_reports_invalid_patterns(self):
        problems = _domain_policy_problems(
            {"allow": ["https://bad.example.com"], "deny": ["ok.example.com"]}
        )
        assert problems
        assert _domain_policy_problems({"allow": ["*.example.com"]}) == []

    def test_enforce_tools_write_rejects_bad_domain_policy(self):
        with pytest.raises(serializers.ValidationError):
            enforce_tools_write(
                {
                    "policy": {
                        "domains": {"allow": ["not a valid domain!"]},
                    }
                }
            )
        enforce_tools_write(
            {
                "policy": {
                    "domains": {"allow": ["*.example.com"]},
                }
            }
        )

    def test_refuse_mcp_secrets_blocks_plaintext_auth_token_on_new_server(self):
        with pytest.raises(serializers.ValidationError):
            refuse_mcp_secrets(
                {
                    "servers": {
                        "srv1": {
                            "url": "https://mcp.example.com",
                            "auth": {"type": "bearer", "token": "plain-secret-token"},
                        }
                    }
                },
                {},
            )

    def test_refuse_connector_changes_blocks_unapproved_catalog_ref_edit(self):
        stored = {
            "servers": {
                "conn1": {
                    "url": "https://conn.example.com",
                    "catalog_ref": "github",
                }
            }
        }
        changed = {
            "servers": {
                "conn1": {
                    "url": "https://conn.example.com",
                    "catalog_ref": "slack",
                }
            }
        }
        with pytest.raises((serializers.ValidationError, ConnectorConfigRefused)):
            refuse_connector_changes(changed, stored)


class TestOrgConfigSecretsSlots:
    def test_encrypt_and_decrypt_secret_slots_round_trip(self):
        cfg = AgentccOrgConfig(
            alerting={
                "channels": [
                    {
                        "name": "pager",
                        "type": "webhook",
                        "url": "https://alerts.example.com/hook",
                        "headers": {"Authorization": "Bearer secret-alert-tok"},
                    }
                ]
            }
        )
        encrypt_config_secrets(cfg, None)
        stored_hdr = cfg.alerting["channels"][0]["headers"]["Authorization"]
        assert stored_hdr.startswith(ENCRYPTED_PREFIX)
        assert is_ciphertext(stored_hdr) is True

        fingerprinted_mask = MASK_STEM + _fingerprint(stored_hdr)

        # Sending fingerprinted mask back keeps encrypted secret when origin matches.
        kept = AgentccOrgConfig(
            alerting={
                "channels": [
                    {
                        "name": "pager",
                        "type": "webhook",
                        "url": "https://alerts.example.com/hook",
                        "headers": {"Authorization": fingerprinted_mask},
                    }
                ]
            }
        )
        encrypt_config_secrets(kept, cfg)
        assert kept.alerting["channels"][0]["headers"]["Authorization"] == stored_hdr

        # Moving URL while keeping fingerprinted mask is refused.
        moved = AgentccOrgConfig(
            alerting={
                "channels": [
                    {
                        "name": "pager",
                        "type": "webhook",
                        "url": "https://attacker.example.com/hook",
                        "headers": {"Authorization": fingerprinted_mask},
                    }
                ]
            }
        )
        with pytest.raises(SecretOriginChanged):
            encrypt_config_secrets(moved, cfg)

        # Sending sentinel with nothing stored is refused.
        missing = AgentccOrgConfig(
            alerting={
                "channels": [
                    {
                        "name": "new-ch",
                        "type": "webhook",
                        "url": "https://alerts.example.com/hook",
                        "headers": {"Authorization": ENCRYPTED_SENTINEL},
                    }
                ]
            }
        )
        with pytest.raises(SecretNotKept):
            encrypt_config_secrets(missing, None)

        # Payload decryption restores plaintext for gateway push.
        payload = decrypt_payload_secrets({"alerting": cfg.alerting})
        assert (
            payload["alerting"]["channels"][0]["headers"]["Authorization"]
            == "Bearer secret-alert-tok"
        )

    def test_alert_url_credential_detection_and_clear_url(self):
        assert alert_url_carries_credential(
            "webhook", "https://user:pass@alerts.example.com/hook"
        )
        assert alert_url_carries_credential(
            "slack", "https://hooks.slack.com/services/T000/B000/XXXX"
        )
        assert not alert_url_carries_credential(
            "webhook", "https://alerts.example.com/hooks/on-call"
        )
        cfg = AgentccOrgConfig(
            alerting={
                "channels": [
                    {
                        "name": "slack-ch",
                        "type": "slack",
                        "url": "https://hooks.slack.com/services/T000/B000/XXXX",
                    }
                ]
            }
        )
        encrypt_config_secrets(cfg, None)
        enc_url = cfg.alerting["channels"][0]["url"]
        assert enc_url.startswith(ENCRYPTED_PREFIX)
        assert clear_url(enc_url) == "https://hooks.slack.com/services/T000/B000/XXXX"
        assert clear_url("https://alerts.example.com/hooks/on-call") == (
            "https://alerts.example.com/hooks/on-call"
        )


class TestGuardrailHardeningUnits:
    def test_guardrail_env_refs_refuses_futureagi_and_external_provider_env_syntax(
        self,
    ):
        with pytest.raises(GuardrailEnvReference):
            reject_guardrail_env_references(
                {
                    "checks": [
                        {
                            "name": "toxicity",
                            "enabled": True,
                            "config": {
                                "provider": "futureagi",
                                "api_key": "${OPENAI_API_KEY}",
                            },
                        }
                    ]
                }
            )
        # Non-expanded fields like blocklist words keep literal ${...}.
        reject_guardrail_env_references(
            {
                "checks": [
                    {
                        "name": "keyword_blocklist",
                        "enabled": True,
                        "config": {"keywords": ["${jndi:ldap://x}"]},
                    }
                ]
            }
        )

    def test_guardrail_urls_validation(self):
        assert is_http_url("https://guardrail.example.com/check") is True
        assert is_http_url("ftp://guardrail.example.com/check") is False
        assert is_http_url("https://user:pass@guardrail.example.com/check") is False
        assert is_http_url("https://guardrail.example.com/\x00bad") is False

        with pytest.raises(BadGuardrailURL):
            reject_changed_bad_guardrail_urls(
                {
                    "checks": [
                        {
                            "name": "webhook_check",
                            "config": {"url": "ftp://bad.example.com"},
                        }
                    ]
                },
                {},
            )
        with pytest.raises(BadAlertingURL):
            reject_changed_bad_alerting_urls(
                {
                    "channels": [
                        {"name": "bad", "type": "webhook", "url": "javascript:alert(1)"}
                    ]
                },
                {},
            )


@pytest.mark.integration
@pytest.mark.django_db
class TestOrgConfigWriterAndGuardrailCredentialsIntegration:
    def test_deep_merge_and_unknown_section_refusal(self, organization):
        assert deep_merge({"a": {"x": 1, "y": 2}}, {"a": {"y": None, "z": 3}}) == {
            "a": {"x": 1, "z": 3}
        }
        with pytest.raises(UnknownConfigSections):
            write_config_version(organization, {"nonexistent_section": {}})

    def test_write_config_version_creates_active_version_and_refuses_bad_guardrail_url(
        self, organization
    ):
        with patch("agentcc.services.config_push.push_org_config", return_value=True):
            cfg, warnings = write_config_version(
                organization,
                {"rate_limiting": {"enabled": False}},
                description="initial safe write",
            )
        assert cfg.version == 1
        assert cfg.is_active is True
        assert warnings == []

        with pytest.raises(BadGuardrailURL):
            write_config_version(
                organization,
                {
                    "guardrails": {
                        "checks": [
                            {
                                "name": "custom_webhook",
                                "enabled": True,
                                "config": {"url": "ftp://bad.example.com/hook"},
                            }
                        ]
                    }
                },
            )
        active = AgentccOrgConfig.no_workspace_objects.get(
            organization=organization, is_active=True
        )
        assert active.version == 1

    def test_guardrail_credentials_encrypts_to_console_policy_and_rejects_foreign_policy(
        self, organization
    ):
        other_organization = Organization.objects.create(name="other-guardrail-org")
        foreign = AgentccGuardrailPolicy.objects.create(
            organization=other_organization,
            name="foreign-policy",
            scope=AgentccGuardrailPolicy.SCOPE_GLOBAL,
            is_active=True,
            checks=[],
        )
        with pytest.raises(GuardrailPolicyNotInOrg):
            _reject_unowned_guardrail_policies(
                organization,
                {"checks": [{"name": "c1", "_policy": str(foreign.id)}]},
            )

        config = AgentccOrgConfig(
            organization=organization,
            guardrails={
                "checks": [
                    {
                        "name": "custom_check",
                        "enabled": True,
                        "config": {
                            "provider": "futureagi",
                            "api_key": "raw-guardrail-secret",
                        },
                    }
                ]
            },
        )
        _encrypt_new_guardrail_credentials(organization, config)
        assert config.guardrails["checks"][0]["config"]["api_key"] == ENCRYPTED_SENTINEL
        console_policy = AgentccGuardrailPolicy.no_workspace_objects.get(
            organization=organization, name=CONSOLE_GUARDRAIL_POLICY
        )
        assert bytes(console_policy.encrypted_check_configs)

    def test_policy_guardrails_merges_active_global_policies(self, organization):
        AgentccGuardrailPolicy.objects.create(
            organization=organization,
            name="global-p1",
            scope=AgentccGuardrailPolicy.SCOPE_GLOBAL,
            priority=1,
            is_active=True,
            checks=[{"name": "pii", "enabled": True}],
        )
        merged, count = policy_guardrails(organization)
        assert count == 1
        assert merged["enabled"] is True
        assert len(merged["checks"]) == 1
        assert merged["checks"][0]["name"] == "pii"
