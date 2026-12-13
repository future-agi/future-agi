"""Unit tests for CredentialManager."""

import pytest
from django.conf import settings

from integrations.services.credentials import CredentialManager

# ---------------------------------------------------------------------------
# Encrypt / Decrypt
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestCredentialManagerEncryptDecrypt:
    def test_round_trip(self):
        creds = {"public_key": "pk-lf-abc", "secret_key": "sk-lf-xyz"}
        encrypted = CredentialManager.encrypt(creds)
        decrypted = CredentialManager.decrypt(encrypted)
        assert decrypted == creds

    def test_encrypt_returns_bytes(self):
        encrypted = CredentialManager.encrypt({"key": "val"})
        assert isinstance(encrypted, bytes)

    def test_decrypt_returns_dict(self):
        encrypted = CredentialManager.encrypt({"a": 1})
        result = CredentialManager.decrypt(encrypted)
        assert isinstance(result, dict)
        assert result["a"] == 1

    def test_encrypt_different_each_time(self):
        """Fernet uses a unique nonce per encryption."""
        creds = {"key": "value"}
        enc1 = CredentialManager.encrypt(creds)
        enc2 = CredentialManager.encrypt(creds)
        assert enc1 != enc2

    def test_decrypt_corrupted_blob_raises(self):
        with pytest.raises(ValueError, match="decrypt"):
            CredentialManager.decrypt(b"not-a-fernet-token")

    def test_decrypt_wrong_key_raises(self):
        """Encrypt with current key, then change key — decrypt should fail."""
        from cryptography.fernet import Fernet

        creds = {"k": "v"}
        encrypted = CredentialManager.encrypt(creds)

        original_key = settings.INTEGRATION_ENCRYPTION_KEY
        try:
            settings.INTEGRATION_ENCRYPTION_KEY = Fernet.generate_key().decode()
            with pytest.raises(ValueError, match="decrypt"):
                CredentialManager.decrypt(encrypted)
        finally:
            settings.INTEGRATION_ENCRYPTION_KEY = original_key

    def test_empty_dict_round_trip(self):
        encrypted = CredentialManager.encrypt({})
        assert CredentialManager.decrypt(encrypted) == {}

    def test_special_characters_preserved(self):
        creds = {"key": "val with 日本語 & spëcial chars!@#$%"}
        encrypted = CredentialManager.encrypt(creds)
        assert CredentialManager.decrypt(encrypted) == creds


# ---------------------------------------------------------------------------
# Key Masking
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestCredentialManagerMasking:
    def test_mask_sk_lf_prefix(self):
        assert CredentialManager.mask_key("sk-lf-abcdef1234") == "sk-lf-****1234"

    def test_mask_pk_lf_prefix(self):
        assert CredentialManager.mask_key("pk-lf-abcdef1234") == "pk-lf-****1234"

    def test_mask_short_string(self):
        result = CredentialManager.mask_key("short")
        assert result == "****hort"

    def test_mask_empty_string(self):
        assert CredentialManager.mask_key("") == ""

    def test_mask_no_prefix_pattern(self):
        result = CredentialManager.mask_key("mykey12345678")
        assert result == "****5678"

    def test_mask_exactly_4_chars(self):
        """4-char string with no prefix: all 4 visible after ****."""
        assert CredentialManager.mask_key("abcd") == "****abcd"

    def test_mask_exactly_1_char(self):
        assert CredentialManager.mask_key("x") == "****x"

    def test_mask_prefix_with_no_rest(self):
        """Prefix only, nothing after it."""
        assert CredentialManager.mask_key("sk-lf-") == "sk-lf-****"

    def test_mask_prefix_with_short_rest(self):
        """Prefix with rest shorter than 4 chars."""
        assert CredentialManager.mask_key("sk-lf-ab") == "sk-lf-****ab"

    def test_mask_uppercase_prefix_no_match(self):
        """Uppercase prefix doesn't match the lowercase regex."""
        assert CredentialManager.mask_key("SK-LF-abcdefgh") == "****efgh"


# ---------------------------------------------------------------------------
# Decrypt edge cases
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestCredentialManagerDecryptEdgeCases:
    def test_decrypt_empty_bytes_raises(self):
        with pytest.raises(ValueError, match="decrypt"):
            CredentialManager.decrypt(b"")

    def test_decrypt_none_raises(self):
        with pytest.raises((TypeError, ValueError)):
            CredentialManager.decrypt(None)

    def test_encrypt_non_serializable_raises(self):
        """Non-JSON-serializable objects should raise TypeError."""
        from datetime import datetime

        with pytest.raises(TypeError):
            CredentialManager.encrypt({"ts": datetime.now()})

    def test_missing_encryption_key_raises(self, settings):
        """If INTEGRATION_ENCRYPTION_KEY is empty, encrypt/decrypt must fail."""
        settings.INTEGRATION_ENCRYPTION_KEY = ""
        with pytest.raises(ValueError, match="INTEGRATION_ENCRYPTION_KEY"):
            CredentialManager.encrypt({"k": "v"})

    def test_none_encryption_key_raises(self, settings):
        """If INTEGRATION_ENCRYPTION_KEY is None, encrypt/decrypt must fail."""
        settings.INTEGRATION_ENCRYPTION_KEY = None
        with pytest.raises(ValueError, match="INTEGRATION_ENCRYPTION_KEY"):
            CredentialManager.encrypt({"k": "v"})


# ---------------------------------------------------------------------------
# Multi-key rotation
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestCredentialManagerMultiKeyRotation:
    def test_integration_encryption_keys_comma_separated_rotation_lifecycle(
        self, settings
    ):
        """Write under key A -> rotate to [B, A] -> rotate blob -> keep only [B]."""
        from cryptography.fernet import Fernet, InvalidToken

        from integrations.services.credentials import (
            UnreadableCredentials,
            needs_reencryption,
            on_newest_key,
            rotate_credentials,
        )

        key_a = Fernet.generate_key().decode()
        key_b = Fernet.generate_key().decode()
        creds = {
            "public_key": "placeholder-public-a",
            "secret_key": "placeholder-secret-a",
        }

        # Step 1: Write under single legacy INTEGRATION_ENCRYPTION_KEY = A.
        settings.INTEGRATION_ENCRYPTION_KEY = key_a
        settings.INTEGRATION_ENCRYPTION_KEYS = ""
        settings.INTEGRATION_ENCRYPTION_PREVIOUS_KEYS = ""
        blob_a = CredentialManager.encrypt(creds)
        assert CredentialManager.decrypt(blob_a) == creds
        assert CredentialManager.on_newest_key(blob_a) is True
        assert CredentialManager.needs_reencryption(blob_a) is False

        # Step 2: Introduce key B ahead of key A via INTEGRATION_ENCRYPTION_KEYS.
        settings.INTEGRATION_ENCRYPTION_KEYS = f" {key_b} , {key_a} "
        assert CredentialManager.decrypt(blob_a) == creds
        assert CredentialManager.unreadable(blob_a) is False
        assert CredentialManager.on_newest_key(blob_a) is False
        assert CredentialManager.needs_reencryption(blob_a) is True
        assert on_newest_key(blob_a) is False
        assert needs_reencryption(blob_a) is True

        # New writes encrypt with newest key B only.
        fresh_b = CredentialManager.encrypt({"token": "placeholder-fresh"})
        assert Fernet(key_b.encode()).decrypt(fresh_b)
        with pytest.raises(InvalidToken):
            Fernet(key_a.encode()).decrypt(fresh_b)
        assert CredentialManager.on_newest_key(fresh_b) is True
        assert CredentialManager.needs_reencryption(fresh_b) is False

        # Rotate blob_a -> blob_rotated (encrypted under key B).
        blob_rotated = rotate_credentials(blob_a)
        assert blob_rotated != blob_a
        assert Fernet(key_b.encode()).decrypt(blob_rotated)
        with pytest.raises(InvalidToken):
            Fernet(key_a.encode()).decrypt(blob_rotated)
        assert CredentialManager.decrypt(blob_rotated) == creds
        assert CredentialManager.on_newest_key(blob_rotated) is True
        assert CredentialManager.needs_reencryption(blob_rotated) is False

        # Step 3: Remove key A (keep only [B]); INTEGRATION_ENCRYPTION_KEY still holds A
        # to prove INTEGRATION_ENCRYPTION_KEYS takes full precedence and truly retires A.
        settings.INTEGRATION_ENCRYPTION_KEYS = key_b
        assert CredentialManager.decrypt(blob_rotated) == creds
        assert CredentialManager.decrypt(fresh_b) == {"token": "placeholder-fresh"}
        assert CredentialManager.unreadable(blob_rotated) is False

        # Unrotated blob_a is now unreadable under [B].
        with pytest.raises(UnreadableCredentials, match="decrypt"):
            CredentialManager.decrypt(blob_a)
        with pytest.raises(UnreadableCredentials, match="decrypt"):
            CredentialManager.rotate_credentials(blob_a)
        assert CredentialManager.unreadable(blob_a) is True
        assert CredentialManager.needs_reencryption(blob_a) is False

    def test_comma_separated_integration_encryption_key_rotation(self, settings):
        """Comma-separated INTEGRATION_ENCRYPTION_KEY works without INTEGRATION_ENCRYPTION_KEYS."""
        from cryptography.fernet import Fernet

        from integrations.services.credentials import UnreadableCredentials

        key_a = Fernet.generate_key().decode()
        key_b = Fernet.generate_key().decode()
        creds = {"api_key": "placeholder-api-val"}

        settings.INTEGRATION_ENCRYPTION_KEYS = ""
        settings.INTEGRATION_ENCRYPTION_PREVIOUS_KEYS = ""
        settings.INTEGRATION_ENCRYPTION_KEY = key_a
        blob_a = CredentialManager.encrypt(creds)

        settings.INTEGRATION_ENCRYPTION_KEY = f"{key_b},{key_a}"
        assert CredentialManager.decrypt(blob_a) == creds
        assert CredentialManager.needs_reencryption(blob_a) is True
        rotated = CredentialManager.rotate_credentials(blob_a)
        assert CredentialManager.needs_reencryption(rotated) is False

        settings.INTEGRATION_ENCRYPTION_KEY = key_b
        assert CredentialManager.decrypt(rotated) == creds
        with pytest.raises(UnreadableCredentials):
            CredentialManager.decrypt(blob_a)

    def test_previous_keys_fallback_setting(self, settings):
        """INTEGRATION_ENCRYPTION_KEY + INTEGRATION_ENCRYPTION_PREVIOUS_KEYS supports multi-gen fallback."""
        from cryptography.fernet import Fernet

        from integrations.services.credentials import UnreadableCredentials

        key_0 = Fernet.generate_key().decode()
        key_1 = Fernet.generate_key().decode()
        key_2 = Fernet.generate_key().decode()

        settings.INTEGRATION_ENCRYPTION_KEYS = ""
        settings.INTEGRATION_ENCRYPTION_PREVIOUS_KEYS = ""

        settings.INTEGRATION_ENCRYPTION_KEY = key_0
        blob_0 = CredentialManager.encrypt({"gen": 0})
        settings.INTEGRATION_ENCRYPTION_KEY = key_1
        blob_1 = CredentialManager.encrypt({"gen": 1})

        # Rotate to key_2 with [key_1, key_0] in INTEGRATION_ENCRYPTION_PREVIOUS_KEYS.
        settings.INTEGRATION_ENCRYPTION_KEY = key_2
        settings.INTEGRATION_ENCRYPTION_PREVIOUS_KEYS = f"{key_1},{key_0}"

        assert CredentialManager.decrypt(blob_0) == {"gen": 0}
        assert CredentialManager.decrypt(blob_1) == {"gen": 1}
        assert CredentialManager.needs_reencryption(blob_0) is True
        assert CredentialManager.needs_reencryption(blob_1) is True

        rot_0 = CredentialManager.rotate_credentials(blob_0)
        rot_1 = CredentialManager.rotate_credentials(blob_1)
        assert CredentialManager.needs_reencryption(rot_0) is False
        assert CredentialManager.needs_reencryption(rot_1) is False

        # Drop previous keys: rotated blobs read cleanly, unrotated fail.
        settings.INTEGRATION_ENCRYPTION_PREVIOUS_KEYS = ""
        assert CredentialManager.decrypt(rot_0) == {"gen": 0}
        assert CredentialManager.decrypt(rot_1) == {"gen": 1}
        with pytest.raises(UnreadableCredentials):
            CredentialManager.decrypt(blob_0)
        with pytest.raises(UnreadableCredentials):
            CredentialManager.decrypt(blob_1)

    def test_sequence_and_memoryview_and_deduplication(self, settings):
        """List/tuple settings, memoryview blobs, and duplicate keys all work cleanly."""
        from cryptography.fernet import Fernet

        key_a = Fernet.generate_key().decode()
        key_b = Fernet.generate_key().decode()

        settings.INTEGRATION_ENCRYPTION_KEYS = [key_a]
        settings.INTEGRATION_ENCRYPTION_PREVIOUS_KEYS = ""
        blob_a = CredentialManager.encrypt({"mode": "list"})

        settings.INTEGRATION_ENCRYPTION_KEYS = [key_b, key_a, key_b]
        assert CredentialManager.decrypt(memoryview(blob_a)) == {"mode": "list"}
        assert CredentialManager.needs_reencryption(memoryview(blob_a)) is True
        rotated = CredentialManager.rotate_credentials(memoryview(blob_a))
        assert CredentialManager.on_newest_key(memoryview(rotated)) is True

    def test_runtime_env_var_fallback_for_rotation_keys(self, monkeypatch):
        """Runtime os.environ INTEGRATION_ENCRYPTION_KEYS works when not overridden on settings."""
        from cryptography.fernet import Fernet

        key_a = Fernet.generate_key().decode()
        key_b = Fernet.generate_key().decode()

        monkeypatch.setenv("INTEGRATION_ENCRYPTION_KEYS", key_a)
        blob_a = CredentialManager.encrypt({"mode": "env"})

        monkeypatch.setenv("INTEGRATION_ENCRYPTION_KEYS", f"{key_b},{key_a}")
        assert CredentialManager.decrypt(blob_a) == {"mode": "env"}
        assert CredentialManager.needs_reencryption(blob_a) is True
        rotated = CredentialManager.rotate_credentials(blob_a)
        assert CredentialManager.on_newest_key(rotated) is True

        monkeypatch.setenv("INTEGRATION_ENCRYPTION_KEYS", key_b)
        assert CredentialManager.decrypt(rotated) == {"mode": "env"}

    def test_malformed_key_in_ring_raises_without_leaking_key_material(self, settings):
        """Any invalid entry fails closed without echoing key material in message or frames."""
        from cryptography.fernet import Fernet

        from integrations.services.credentials import EncryptionKeyNotConfigured

        good = Fernet.generate_key().decode()
        bad = "not-a-valid-fernet-key-sentinel-99"

        settings.INTEGRATION_ENCRYPTION_KEYS = f"{good},{bad}"
        settings.INTEGRATION_ENCRYPTION_PREVIOUS_KEYS = ""
        with pytest.raises(EncryptionKeyNotConfigured) as exc_info:
            CredentialManager.encrypt({"k": "v"})
        assert "entry 1" in str(exc_info.value)
        assert bad not in str(exc_info.value)
        assert good not in str(exc_info.value)
        assert exc_info.value.__cause__ is None

        tb = exc_info.value.__traceback__.tb_next
        while tb is not None:
            frame_repr = repr(dict(tb.tb_frame.f_locals))
            assert bad not in frame_repr
            assert good not in frame_repr
            tb = tb.tb_next

    def test_previous_keys_alone_without_primary_key_fails_closed(self, settings):
        """Never silently encrypt with a retired previous key if primary key is unset."""
        from cryptography.fernet import Fernet

        from integrations.services.credentials import EncryptionKeyNotConfigured

        settings.INTEGRATION_ENCRYPTION_KEYS = ""
        settings.INTEGRATION_ENCRYPTION_KEY = ""
        settings.INTEGRATION_ENCRYPTION_PREVIOUS_KEYS = Fernet.generate_key().decode()
        with pytest.raises(
            EncryptionKeyNotConfigured, match="INTEGRATION_ENCRYPTION_KEY"
        ):
            CredentialManager.encrypt({"k": "v"})

    def test_ephemeral_guard_blocks_single_key_outside_local_or_test(
        self, settings, monkeypatch
    ):
        """Ephemeral single key is refused in production; explicit INTEGRATION_ENCRYPTION_KEYS is allowed."""
        from cryptography.fernet import Fernet

        from integrations.services.credentials import EncryptionKeyNotConfigured

        monkeypatch.setenv("ENV_TYPE", "production")
        settings.ENV_TYPE = "production"
        settings.INTEGRATION_ENCRYPTION_KEY = Fernet.generate_key().decode()
        settings.INTEGRATION_ENCRYPTION_KEY_EPHEMERAL = True
        settings.INTEGRATION_ENCRYPTION_KEYS = ""
        settings.INTEGRATION_ENCRYPTION_PREVIOUS_KEYS = ""

        with pytest.raises(EncryptionKeyNotConfigured, match="ephemeral"):
            CredentialManager.encrypt({"k": "v"})

        # Explicit INTEGRATION_ENCRYPTION_KEYS overrides the ephemeral fallback cleanly.
        settings.INTEGRATION_ENCRYPTION_KEYS = Fernet.generate_key().decode()
        blob = CredentialManager.encrypt({"k": "v"})
        assert CredentialManager.decrypt(blob) == {"k": "v"}


def test_classify_blob_and_fernet_cache_respects_key_rotation(settings):
    """classify_blob classifies newest/rotatable/undecryptable in one pass and reflects key changes."""
    from cryptography.fernet import Fernet

    from integrations.services.credentials import CredentialManager

    k1 = Fernet.generate_key().decode()
    k2 = Fernet.generate_key().decode()
    k3 = Fernet.generate_key().decode()

    settings.INTEGRATION_ENCRYPTION_KEYS = [k1]
    settings.INTEGRATION_ENCRYPTION_KEY = k1
    settings.INTEGRATION_ENCRYPTION_PREVIOUS_KEYS = []
    blob_k1 = CredentialManager.encrypt({"token": "v1"})
    assert CredentialManager.classify_blob(blob_k1) == "newest"

    settings.INTEGRATION_ENCRYPTION_KEYS = [k2, k1]
    settings.INTEGRATION_ENCRYPTION_KEY = k2
    blob_k2 = CredentialManager.encrypt({"token": "v2"})
    assert CredentialManager.classify_blob(blob_k2) == "newest"
    assert CredentialManager.classify_blob(blob_k1) == "rotatable"

    settings.INTEGRATION_ENCRYPTION_KEYS = [k3]
    settings.INTEGRATION_ENCRYPTION_KEY = k3
    assert CredentialManager.classify_blob(blob_k1) == "undecryptable"
