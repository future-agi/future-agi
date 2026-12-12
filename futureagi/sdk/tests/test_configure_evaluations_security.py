"""Security tests for ExternalEvalConfig credential allowlisting and at-rest encryption."""

from cryptography.fernet import Fernet
from django.test import override_settings

from tracer.models.external_eval_config import ExternalEvalConfig, PlatformChoices


class TestExternalEvalConfigCredentialSecurity:
    def test_filter_allowed_credentials_strips_undeclared_fields(self):
        raw = {
            "langfuse_secret_key": "sk-lf-test-123",
            "langfuse_public_key": "pk-lf-test-123",
            "langfuse_host": "https://cloud.langfuse.com",
            "trace_id": "tr-1",
            "span_id": "sp-1",
            "unexpected_token": "should-not-be-stored",
            "arbitrary_blob": {"nested": True},
        }
        filtered = ExternalEvalConfig.filter_allowed_credentials(
            PlatformChoices.LANGFUSE, raw
        )
        assert set(filtered.keys()) == {
            "langfuse_secret_key",
            "langfuse_public_key",
            "langfuse_host",
            "trace_id",
            "span_id",
        }
        assert "unexpected_token" not in filtered
        assert "arbitrary_blob" not in filtered

    def test_secret_key_is_encrypted_at_rest_and_decrypts_cleanly(self):
        key = Fernet.generate_key().decode()
        with override_settings(
            INTEGRATION_ENCRYPTION_KEY=key,
            INTEGRATION_ENCRYPTION_KEY_EPHEMERAL=False,
        ):
            raw = {
                "langfuse_secret_key": "sk-lf-super-secret",
                "langfuse_public_key": "pk-lf-public",
                "langfuse_host": "https://cloud.langfuse.com",
            }
            encrypted = ExternalEvalConfig.encrypt_credentials(raw)
            stored_secret = encrypted["langfuse_secret_key"]
            assert stored_secret.startswith(ExternalEvalConfig.ENC_PREFIX)
            assert "sk-lf-super-secret" not in stored_secret
            assert encrypted["langfuse_public_key"] == "pk-lf-public"

            # Re-encrypting is idempotent (never double-encrypts).
            encrypted_again = ExternalEvalConfig.encrypt_credentials(encrypted)
            assert encrypted_again["langfuse_secret_key"] == stored_secret

            cfg = ExternalEvalConfig(
                platform=PlatformChoices.LANGFUSE,
                credentials=encrypted,
            )
            decrypted = cfg.get_decrypted_credentials()
            assert decrypted["langfuse_secret_key"] == "sk-lf-super-secret"
            assert decrypted["langfuse_public_key"] == "pk-lf-public"

            # Legacy plaintext rows continue to read cleanly.
            legacy_cfg = ExternalEvalConfig(
                platform=PlatformChoices.LANGFUSE,
                credentials=raw,
            )
            assert (
                legacy_cfg.get_decrypted_credentials()["langfuse_secret_key"]
                == "sk-lf-super-secret"
            )
