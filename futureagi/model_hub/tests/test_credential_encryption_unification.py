"""Cross-module unification and legacy-compatibility tests for Model Hub encryption.

Verifies that ``model_hub.utils.credential_encryption`` and the facade
``model_hub.services.key_at_rest`` share one canonical Fernet ``enc::`` envelope,
key-health check, and legacy salted-base64 codec, and preserve 100% backward-compatible
decryption across all historical ciphertext formats and key-rotation configurations.

No database is required.
"""

from __future__ import annotations

import base64
import os
from unittest.mock import patch

import pytest
from cryptography.fernet import Fernet
from django.test import override_settings

from integrations.services.credentials import (
    CredentialManager,
    EncryptionKeyNotConfigured,
)
from model_hub.services import key_at_rest
from model_hub.utils import credential_encryption


def _legacy_b64(plaintext: str, secret_key: str) -> str:
    salt = secret_key[:16].encode("utf-8")
    return base64.b64encode(salt + plaintext.encode("utf-8")).decode("ascii")


def _clean_env(env_type: str = "production") -> dict[str, str]:
    return {"ENV_TYPE": env_type}


def _clear_key_env() -> None:
    for name in (
        "INTEGRATION_ENCRYPTION_KEY",
        "INTEGRATION_ENCRYPTION_KEYS",
        "INTEGRATION_ENCRYPTION_PREVIOUS_KEYS",
        credential_encryption.WRITE_FERNET_SETTING,
    ):
        os.environ.pop(name, None)


class TestCanonicalUnification:
    def test_shared_primitives_are_single_source_of_truth(self):
        assert key_at_rest.ENCRYPTED_PREFIX == credential_encryption.ENCRYPTED_PREFIX
        assert key_at_rest.NO_KEY == credential_encryption.NO_KEY
        assert key_at_rest.EPHEMERAL_KEY == credential_encryption.EPHEMERAL_KEY
        assert key_at_rest.MALFORMED_KEY == credential_encryption.MALFORMED_KEY
        assert key_at_rest.KEY_FIX == credential_encryption.KEY_FIX
        assert key_at_rest.key_problem is credential_encryption.key_problem
        assert key_at_rest.stable_key is credential_encryption.has_stable_encryption_key
        assert key_at_rest.legacy_decode is credential_encryption.decode_legacy_lenient
        assert (
            key_at_rest._fernet_shaped is credential_encryption.is_fernet_shaped_token
        )
        assert key_at_rest._is_token is credential_encryption.is_encrypted_token_shape

    def test_cross_module_fernet_round_trip(self):
        k1 = Fernet.generate_key().decode()
        with (
            patch.dict(os.environ, _clean_env("production"), clear=False),
            override_settings(
                SECRET_KEY="current-secret-key-0123456789abcdef",
                INTEGRATION_ENCRYPTION_KEY=k1,
                INTEGRATION_ENCRYPTION_KEYS="",
                INTEGRATION_ENCRYPTION_PREVIOUS_KEYS="",
                INTEGRATION_ENCRYPTION_KEY_EPHEMERAL=False,
                ENV_TYPE="production",
            ),
        ):
            _clear_key_env()

            # Encrypted via key_at_rest -> read by credential_encryption and key_at_rest
            ct_kar = key_at_rest.encrypt("provider-secret-alpha")
            assert ct_kar.startswith(credential_encryption.ENCRYPTED_PREFIX)
            assert credential_encryption.is_encrypted_credential(ct_kar) is True
            assert (
                credential_encryption.decrypt_credential_value(ct_kar)
                == "provider-secret-alpha"
            )
            assert key_at_rest.read(ct_kar) == (
                key_at_rest.CIPHERTEXT,
                "provider-secret-alpha",
            )
            assert key_at_rest.reveal(ct_kar, "api key") == "provider-secret-alpha"

            # Encrypted via credential_encryption -> read by key_at_rest and credential_encryption
            ct_ce = credential_encryption.encrypt_credential_value(
                "provider-secret-beta"
            )
            assert ct_ce is not None
            assert ct_ce.startswith(key_at_rest.ENCRYPTED_PREFIX)
            assert key_at_rest.read(ct_ce) == (
                key_at_rest.CIPHERTEXT,
                "provider-secret-beta",
            )
            assert key_at_rest.reveal(ct_ce, "api key") == "provider-secret-beta"
            assert key_at_rest.mask(ct_ce, loaded=ct_ce) == "prov**********beta"

            # Unchanged ciphertext preserved byte-for-byte across both sealing paths
            kept_ce, plain_ce = credential_encryption.seal_credential_value(
                ct_kar, loaded_value=ct_kar
            )
            assert kept_ce == ct_kar
            assert plain_ce == "provider-secret-alpha"
            assert key_at_rest.encrypt_tree(ct_ce, loaded=ct_ce) == ct_ce

    def test_cross_module_json_trees_interoperate(self):
        k1 = Fernet.generate_key().decode()
        payload = {
            "api_key": "api-tree-value-1234",
            "nested": {"token": "tok-nested-5678", "items": ["item-secret-9012"]},
            "empty": "",
            "retries": 3,
            "enabled": True,
        }
        with (
            patch.dict(os.environ, _clean_env("production"), clear=False),
            override_settings(
                SECRET_KEY="current-secret-key-0123456789abcdef",
                INTEGRATION_ENCRYPTION_KEY=k1,
                INTEGRATION_ENCRYPTION_KEYS="",
                INTEGRATION_ENCRYPTION_PREVIOUS_KEYS="",
                INTEGRATION_ENCRYPTION_KEY_EPHEMERAL=False,
                ENV_TYPE="production",
            ),
        ):
            _clear_key_env()

            sealed_ce, plain_ce = credential_encryption.seal_credential_json(payload)
            assert plain_ce == payload
            assert (
                key_at_rest.reveal_tree(sealed_ce, "config", loaded=sealed_ce)
                == payload
            )

            sealed_kar = key_at_rest.encrypt_tree(payload, loaded=None)
            assert credential_encryption.decrypt_credential_json(sealed_kar) == payload


class TestMultiKeyRotationAndKeyHealth:
    def test_rotation_via_keys_list_and_previous_keys(self):
        k1 = Fernet.generate_key().decode()
        k2 = Fernet.generate_key().decode()
        k3 = Fernet.generate_key().decode()

        with (
            patch.dict(os.environ, _clean_env("production"), clear=False),
            override_settings(
                INTEGRATION_ENCRYPTION_KEY=k1,
                INTEGRATION_ENCRYPTION_KEYS="",
                INTEGRATION_ENCRYPTION_PREVIOUS_KEYS="",
                INTEGRATION_ENCRYPTION_KEY_EPHEMERAL=False,
                ENV_TYPE="production",
            ),
        ):
            _clear_key_env()
            tok_k1 = key_at_rest.encrypt("rotated-secret-1")

        # k2 primary + k1 in INTEGRATION_ENCRYPTION_PREVIOUS_KEYS
        with (
            patch.dict(os.environ, _clean_env("production"), clear=False),
            override_settings(
                INTEGRATION_ENCRYPTION_KEY=k2,
                INTEGRATION_ENCRYPTION_KEYS="",
                INTEGRATION_ENCRYPTION_PREVIOUS_KEYS=k1,
                INTEGRATION_ENCRYPTION_KEY_EPHEMERAL=False,
                ENV_TYPE="production",
            ),
        ):
            _clear_key_env()
            assert credential_encryption.key_problem() is None
            assert key_at_rest.reveal(tok_k1, "k1") == "rotated-secret-1"
            assert (
                credential_encryption.decrypt_credential_value(tok_k1)
                == "rotated-secret-1"
            )
            tok_k2 = credential_encryption.encrypt_credential_value("rotated-secret-2")
            assert tok_k2 is not None
            assert key_at_rest.reveal(tok_k2, "k2") == "rotated-secret-2"

        # k3 primary + [k2, k1] via INTEGRATION_ENCRYPTION_KEYS
        with (
            patch.dict(os.environ, _clean_env("production"), clear=False),
            override_settings(
                INTEGRATION_ENCRYPTION_KEY="",
                INTEGRATION_ENCRYPTION_KEYS=[k3, k2, k1],
                INTEGRATION_ENCRYPTION_PREVIOUS_KEYS="",
                INTEGRATION_ENCRYPTION_KEY_EPHEMERAL=True,
                ENV_TYPE="production",
            ),
        ):
            _clear_key_env()
            assert credential_encryption.key_problem() is None
            assert credential_encryption.has_persistent_encryption_key() is True
            assert key_at_rest.reveal(tok_k1, "k1") == "rotated-secret-1"
            assert key_at_rest.reveal(tok_k2, "k2") == "rotated-secret-2"

        # Drop k1: tok_k1 fails closed across both modules
        with (
            patch.dict(os.environ, _clean_env("production"), clear=False),
            override_settings(
                INTEGRATION_ENCRYPTION_KEY=k3,
                INTEGRATION_ENCRYPTION_KEYS="",
                INTEGRATION_ENCRYPTION_PREVIOUS_KEYS="",
                INTEGRATION_ENCRYPTION_KEY_EPHEMERAL=False,
                ENV_TYPE="production",
            ),
        ):
            _clear_key_env()
            assert key_at_rest.read(tok_k1) == (key_at_rest.UNREADABLE, None)
            with pytest.raises(key_at_rest.KeyUnreadable):
                key_at_rest.reveal(tok_k1, "k1")
            assert credential_encryption.decrypt_credential_value(tok_k1) is None

    def test_key_problem_flags_malformed_previous_key(self):
        k1 = Fernet.generate_key().decode()
        with (
            patch.dict(os.environ, _clean_env("production"), clear=False),
            override_settings(
                INTEGRATION_ENCRYPTION_KEY=k1,
                INTEGRATION_ENCRYPTION_KEYS="",
                INTEGRATION_ENCRYPTION_PREVIOUS_KEYS="not-a-valid-fernet-key",
                INTEGRATION_ENCRYPTION_KEY_EPHEMERAL=False,
                ENV_TYPE="production",
            ),
        ):
            _clear_key_env()
            assert (
                credential_encryption.key_problem()
                == credential_encryption.MALFORMED_KEY
            )
            assert key_at_rest.stable_key() is False
            assert credential_encryption.has_persistent_encryption_key() is False

    def test_fail_closed_and_local_fallback_behavior(self):
        with (
            patch.dict(os.environ, _clean_env("production"), clear=False),
            override_settings(
                SECRET_KEY="prod-secret-key-0123456789abcdef",
                INTEGRATION_ENCRYPTION_KEY="",
                INTEGRATION_ENCRYPTION_KEYS="",
                INTEGRATION_ENCRYPTION_PREVIOUS_KEYS="",
                INTEGRATION_ENCRYPTION_KEY_EPHEMERAL=False,
                ENV_TYPE="production",
            ),
        ):
            _clear_key_env()
            assert credential_encryption.key_problem() == credential_encryption.NO_KEY
            with pytest.raises(EncryptionKeyNotConfigured):
                key_at_rest.encrypt("must-fail-closed")

        # In explicit ENV_TYPE=test without a key, key_at_rest uses canonical legacy salted base64
        with (
            patch.dict(os.environ, _clean_env("test"), clear=False),
            override_settings(
                SECRET_KEY="test-secret-key-0123456789abcdef",
                INTEGRATION_ENCRYPTION_KEY="",
                INTEGRATION_ENCRYPTION_KEYS="",
                INTEGRATION_ENCRYPTION_PREVIOUS_KEYS="",
                INTEGRATION_ENCRYPTION_KEY_EPHEMERAL=False,
                ENV_TYPE="test",
            ),
        ):
            _clear_key_env()
            legacy_tok = key_at_rest.encrypt("local-fallback-secret")
            assert legacy_tok == _legacy_b64(
                "local-fallback-secret", "test-secret-key-0123456789abcdef"
            )
            assert (
                credential_encryption.decrypt_credential_value(legacy_tok)
                == "local-fallback-secret"
            )
            assert key_at_rest.reveal(legacy_tok, "test") == "local-fallback-secret"


class TestLegacyAndOracleBackwardCompatibility:
    def test_current_and_rotated_secret_key_legacy_rows_decrypt_in_both_modules(self):
        k1 = Fernet.generate_key().decode()
        current_sk = "current-secret-key-0123456789abcdef"
        previous_sk = "earlier-secret-key-fedcba9876543210"
        legacy_current = _legacy_b64("legacy-current-value", current_sk)
        legacy_rotated = _legacy_b64("legacy-rotated-value", previous_sk)
        plain_non_b64 = "not-base64!@#plain-leaf"

        with (
            patch.dict(os.environ, _clean_env("production"), clear=False),
            override_settings(
                SECRET_KEY=current_sk,
                INTEGRATION_ENCRYPTION_KEY=k1,
                INTEGRATION_ENCRYPTION_KEYS="",
                INTEGRATION_ENCRYPTION_PREVIOUS_KEYS="",
                INTEGRATION_ENCRYPTION_KEY_EPHEMERAL=False,
                ENV_TYPE="production",
            ),
        ):
            _clear_key_env()

            # Current SECRET_KEY salted base64
            assert (
                credential_encryption.decrypt_credential_value(legacy_current)
                == "legacy-current-value"
            )
            assert key_at_rest.read(legacy_current) == (
                key_at_rest.LEGACY,
                "legacy-current-value",
            )

            # Earlier rotated SECRET_KEY salted base64 (16-byte UTF-8 salt fallback)
            assert (
                credential_encryption.decrypt_credential_value(legacy_rotated)
                == "legacy-rotated-value"
            )
            assert key_at_rest.read(legacy_rotated) == (
                key_at_rest.LEGACY,
                "legacy-rotated-value",
            )

            # Plaintext non-base64 leaf stays intact
            assert (
                credential_encryption.decrypt_credential_value(plain_non_b64)
                == plain_non_b64
            )
            assert key_at_rest.read(plain_non_b64) == (
                key_at_rest.LEGACY,
                plain_non_b64,
            )

            # Re-saving an unchanged legacy row upgrades it to enc:: in both modules
            upgraded_ce, plain_ce = credential_encryption.seal_credential_value(
                legacy_current, loaded_value=legacy_current
            )
            assert upgraded_ce.startswith(credential_encryption.ENCRYPTED_PREFIX)
            assert plain_ce == "legacy-current-value"
            assert key_at_rest.reveal(upgraded_ce, "upgraded") == "legacy-current-value"

            upgraded_kar = key_at_rest.encrypt_tree(
                legacy_rotated, loaded=legacy_rotated
            )
            assert upgraded_kar.startswith(key_at_rest.ENCRYPTED_PREFIX)
            assert (
                credential_encryption.decrypt_credential_value(upgraded_kar)
                == "legacy-rotated-value"
            )

    def test_legacy_wrapped_fernet_and_cross_row_oracle_guards(self):
        k1 = Fernet.generate_key().decode()
        sk = "current-secret-key-0123456789abcdef"

        with (
            patch.dict(os.environ, _clean_env("production"), clear=False),
            override_settings(
                SECRET_KEY=sk,
                INTEGRATION_ENCRYPTION_KEY=k1,
                INTEGRATION_ENCRYPTION_KEYS="",
                INTEGRATION_ENCRYPTION_PREVIOUS_KEYS="",
                INTEGRATION_ENCRYPTION_KEY_EPHEMERAL=False,
                ENV_TYPE="production",
            ),
        ):
            _clear_key_env()
            victim_ct = credential_encryption.encrypt_credential_value(
                "victim-secret-9999"
            )
            assert victim_ct is not None

            # 1. Old-pod legacy-wrapped enc:: row:
            #    - credential_encryption defensively unwraps and detects it for repair
            #    - key_at_rest marks it UNREADABLE so --check / --repair-wrapped catches it
            wrapped = _legacy_b64(victim_ct, sk)
            assert credential_encryption._is_legacy_wrapped_fernet(wrapped) is True
            assert (
                credential_encryption.decrypt_credential_value(wrapped)
                == "victim-secret-9999"
            )
            assert key_at_rest.read(wrapped) == (key_at_rest.UNREADABLE, None)

            # 2. Caller-pasted ciphertext as a new key (loaded=None):
            #    Neither module decrypts the victim's secret.
            pasted_ce, pasted_plain = credential_encryption.seal_credential_value(
                victim_ct, loaded_value=None
            )
            assert pasted_ce != victim_ct
            assert pasted_plain == victim_ct
            assert (
                credential_encryption.decrypt_credential_value(pasted_ce) == victim_ct
            )

            pasted_kar = key_at_rest.encrypt_tree(victim_ct, loaded=None)
            assert pasted_kar != victim_ct
            assert key_at_rest.read(pasted_kar) == (key_at_rest.UNREADABLE, None)
            with pytest.raises(key_at_rest.KeyUnreadable):
                key_at_rest.reveal(pasted_kar, "pasted")

            # 3. Malformed Fernet envelope (valid Fernet token, wrong JSON shape)
            raw_bad_envelope = (
                credential_encryption.ENCRYPTED_PREFIX
                + CredentialManager.encrypt({"wrong": 123}).decode("ascii")
            )
            assert (
                credential_encryption.decrypt_credential_value(raw_bad_envelope) is None
            )
            assert key_at_rest.read(raw_bad_envelope) == (key_at_rest.UNREADABLE, None)


class TestManagementCommandAndRolloutFlagHelpers:
    def test_keys_at_rest_command_helpers_use_canonical_codec(self):
        from model_hub.management.commands import model_hub_keys_at_rest as cmd

        k1 = Fernet.generate_key().decode()
        sk = "current-secret-key-0123456789abcdef"
        with (
            patch.dict(os.environ, _clean_env("production"), clear=False),
            override_settings(
                SECRET_KEY=sk,
                INTEGRATION_ENCRYPTION_KEY=k1,
                INTEGRATION_ENCRYPTION_KEYS="",
                INTEGRATION_ENCRYPTION_PREVIOUS_KEYS="",
                INTEGRATION_ENCRYPTION_KEY_EPHEMERAL=False,
                ENV_TYPE="production",
            ),
        ):
            _clear_key_env()

            legacy_val = cmd._encode_legacy_secret("cmd-secret-1234")
            assert legacy_val == credential_encryption.encode_legacy_salted(
                "cmd-secret-1234"
            )
            assert cmd._decode_legacy_base64(legacy_val) == "cmd-secret-1234"
            assert cmd._scan_value(legacy_val) == (1, 0, 0, 0)

            encrypted_val, changed = cmd._encrypt_value(legacy_val)
            assert changed is True
            assert encrypted_val.startswith(credential_encryption.ENCRYPTED_PREFIX)
            assert cmd._scan_value(encrypted_val) == (0, 1, 0, 0)
            assert (
                credential_encryption.decrypt_credential_value(encrypted_val)
                == "cmd-secret-1234"
            )

            # Wrapped enc:: token detected and repaired back to canonical enc::
            wrapped = cmd._encode_legacy_secret(encrypted_val)
            assert cmd._scan_value(wrapped) == (0, 0, 1, 1)
            repaired, rep_changed = cmd._repair_value(wrapped)
            assert rep_changed is True
            assert repaired == encrypted_val

            # Reverted back to legacy salted base64 readable by both modules
            reverted, rev_changed = cmd._to_legacy_value(encrypted_val)
            assert rev_changed is True
            assert reverted == legacy_val
            assert (
                credential_encryption.decrypt_credential_value(reverted)
                == "cmd-secret-1234"
            )
            assert key_at_rest.reveal(reverted, "reverted") == "cmd-secret-1234"

    def test_write_fernet_opt_out_and_default_fallback(self):
        k1 = Fernet.generate_key().decode()
        sk = "current-secret-key-0123456789abcdef"
        credential_encryption._warn_default_write_unavailable.cache_clear()
        try:
            with (
                patch.dict(
                    os.environ,
                    {
                        "ENV_TYPE": "production",
                        credential_encryption.WRITE_FERNET_SETTING: "false",
                    },
                    clear=False,
                ),
                override_settings(
                    SECRET_KEY=sk,
                    INTEGRATION_ENCRYPTION_KEY=k1,
                    INTEGRATION_ENCRYPTION_KEYS="",
                    INTEGRATION_ENCRYPTION_PREVIOUS_KEYS="",
                    INTEGRATION_ENCRYPTION_KEY_EPHEMERAL=False,
                    ENV_TYPE="production",
                ),
            ):
                os.environ.pop("INTEGRATION_ENCRYPTION_KEYS", None)
                os.environ.pop("INTEGRATION_ENCRYPTION_PREVIOUS_KEYS", None)
                assert credential_encryption.fernet_writes_opted_out() is True
                assert credential_encryption.should_write_fernet_credentials() is False

                sealed, plain = credential_encryption.seal_credential_value(
                    "opt-out-secret"
                )
                assert plain == "opt-out-secret"
                assert sealed == _legacy_b64("opt-out-secret", sk)
                assert key_at_rest.reveal(sealed, "opt-out") == "opt-out-secret"
        finally:
            credential_encryption._warn_default_write_unavailable.cache_clear()
