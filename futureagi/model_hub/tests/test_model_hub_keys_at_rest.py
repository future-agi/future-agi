"""Unit and DB tests for key_at_rest encryption/rotation and model_hub_keys_at_rest."""

from __future__ import annotations

import base64
import io
import os
from unittest.mock import patch

import pytest
from cryptography.fernet import Fernet
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import override_settings

from accounts.tests.legacy_org_helpers import org_with_workspace
from integrations.services.credentials import EncryptionKeyNotConfigured
from model_hub.models.api_key import ApiKey, SecretModel
from model_hub.models.custom_models import CustomAIModel
from model_hub.services import key_at_rest
from tfc.settings import settings as tfc_settings
from tfc.utils.compose_secrets import FORMER_COMPOSE_SECRET_KEY


def _legacy_salted(clear: str) -> str:
    salt = str(tfc_settings.SECRET_KEY)[:16].encode()
    return base64.b64encode(salt + clear.encode("utf-8")).decode("utf-8")


class TestKeyAtRestEncryptionAndRotation:
    def test_encrypt_decrypt_and_key_rotation(self):
        k1 = Fernet.generate_key().decode()
        k2 = Fernet.generate_key().decode()
        with (
            patch.dict(os.environ, {"ENV_TYPE": "production"}, clear=False),
            override_settings(
                INTEGRATION_ENCRYPTION_KEY=k1,
                INTEGRATION_ENCRYPTION_KEYS="",
                INTEGRATION_ENCRYPTION_KEY_EPHEMERAL=False,
                ENV_TYPE="production",
            ),
        ):
            os.environ.pop("INTEGRATION_ENCRYPTION_KEYS", None)
            tok_old = key_at_rest.encrypt("provider-secret-old")
            assert tok_old.startswith(key_at_rest.ENCRYPTED_PREFIX)
            assert key_at_rest.reveal(tok_old, "api key") == "provider-secret-old"

        # Rotate primary key to k2 while retaining k1 for decryption
        with (
            patch.dict(os.environ, {"ENV_TYPE": "production"}, clear=False),
            override_settings(
                INTEGRATION_ENCRYPTION_KEY="",
                INTEGRATION_ENCRYPTION_KEYS=[k2, k1],
                INTEGRATION_ENCRYPTION_KEY_EPHEMERAL=False,
                ENV_TYPE="production",
            ),
        ):
            os.environ.pop("INTEGRATION_ENCRYPTION_KEYS", None)
            assert key_at_rest.read(tok_old) == (
                key_at_rest.CIPHERTEXT,
                "provider-secret-old",
            )
            tok_new = key_at_rest.encrypt("provider-secret-new")
            assert key_at_rest.reveal(tok_new, "api key") == "provider-secret-new"

        # With only k2, tok_old becomes unreadable (never falls back)
        with (
            patch.dict(os.environ, {"ENV_TYPE": "production"}, clear=False),
            override_settings(
                INTEGRATION_ENCRYPTION_KEY=k2,
                INTEGRATION_ENCRYPTION_KEYS="",
                INTEGRATION_ENCRYPTION_KEY_EPHEMERAL=False,
                ENV_TYPE="production",
            ),
        ):
            os.environ.pop("INTEGRATION_ENCRYPTION_KEYS", None)
            assert key_at_rest.read(tok_old) == (key_at_rest.UNREADABLE, None)
            with pytest.raises(key_at_rest.KeyUnreadable):
                key_at_rest.reveal(tok_old, "provider key")
            assert (
                key_at_rest.mask(tok_old, loaded=tok_old) == key_at_rest.UNREADABLE_MASK
            )

    def test_encrypt_fails_closed_without_key_outside_local_or_test(self):
        with (
            patch.dict(os.environ, {"ENV_TYPE": "production"}, clear=False),
            override_settings(
                INTEGRATION_ENCRYPTION_KEY="",
                INTEGRATION_ENCRYPTION_KEYS="",
                INTEGRATION_ENCRYPTION_KEY_EPHEMERAL=False,
                ENV_TYPE="production",
            ),
        ):
            os.environ.pop("INTEGRATION_ENCRYPTION_KEYS", None)
            with pytest.raises(EncryptionKeyNotConfigured):
                key_at_rest.encrypt("must-not-downgrade")

    def test_pasted_ciphertext_cannot_decrypt_another_rows_secret(self):
        k1 = Fernet.generate_key().decode()
        with (
            patch.dict(os.environ, {"ENV_TYPE": "test"}, clear=False),
            override_settings(
                INTEGRATION_ENCRYPTION_KEY=k1,
                INTEGRATION_ENCRYPTION_KEYS="",
                INTEGRATION_ENCRYPTION_KEY_EPHEMERAL=False,
                ENV_TYPE="test",
            ),
        ):
            os.environ.pop("INTEGRATION_ENCRYPTION_KEYS", None)
            victim_token = key_at_rest.encrypt("victim-secret-12345678")
            # Attacker pastes victim_token as a brand-new key (loaded=None)
            re_encrypted = key_at_rest.encrypt_tree(victim_token, loaded=None)
            assert re_encrypted != victim_token
            # Reading back sees inner enc:: token and marks UNREADABLE
            assert key_at_rest.read(re_encrypted) == (key_at_rest.UNREADABLE, None)
            with pytest.raises(key_at_rest.KeyUnreadable):
                key_at_rest.reveal(re_encrypted, "pasted key")

    def test_encrypt_tree_reveal_tree_and_mask(self):
        k1 = Fernet.generate_key().decode()
        with (
            patch.dict(os.environ, {"ENV_TYPE": "test"}, clear=False),
            override_settings(
                INTEGRATION_ENCRYPTION_KEY=k1,
                INTEGRATION_ENCRYPTION_KEYS="",
                INTEGRATION_ENCRYPTION_KEY_EPHEMERAL=False,
                ENV_TYPE="test",
            ),
        ):
            os.environ.pop("INTEGRATION_ENCRYPTION_KEYS", None)
            raw_tree = {
                "api_key": "sk-test-value-9999",
                "nested": ["item-secret-aaaa"],
                "empty": "",
            }
            stored = key_at_rest.encrypt_tree(raw_tree, loaded=None)
            assert stored["api_key"].startswith(key_at_rest.ENCRYPTED_PREFIX)
            assert stored["nested"][0].startswith(key_at_rest.ENCRYPTED_PREFIX)
            assert stored["empty"] == ""

            # Unchanged stored ciphertext keeps identical ciphertext on re-save
            resaved = key_at_rest.encrypt_tree(stored, loaded=stored)
            assert resaved == stored

            revealed = key_at_rest.reveal_tree(stored, "config", loaded=stored)
            assert revealed == raw_tree

            masked = key_at_rest.mask(
                stored,
                loaded=stored,
                hide=lambda s: s.startswith("item-"),
            )
            assert masked["api_key"] == "sk-t******9999"
            assert masked["nested"] == [key_at_rest.HIDDEN_MASK]
            assert masked["empty"] == ""


@pytest.mark.django_db
class TestModelHubKeysAtRestCommand:
    def test_check_encrypt_repair_wrapped_and_to_legacy_lifecycle(self):
        org, ws = org_with_workspace("Keys At Rest Org")
        k1 = Fernet.generate_key().decode()

        legacy_api = _legacy_salted("api-secret-value-1111")
        legacy_cfg = {"secret_token": _legacy_salted("cfg-secret-value-2222")}
        legacy_secret = _legacy_salted("dataset-secret-value-3333")
        legacy_custom = {"api_key": _legacy_salted("custom-secret-value-4444")}

        with (
            patch.dict(os.environ, {"ENV_TYPE": "test"}, clear=False),
            override_settings(
                INTEGRATION_ENCRYPTION_KEY=k1,
                INTEGRATION_ENCRYPTION_KEYS="",
                INTEGRATION_ENCRYPTION_KEY_EPHEMERAL=False,
                ENV_TYPE="test",
            ),
        ):
            os.environ.pop("INTEGRATION_ENCRYPTION_KEYS", None)

            api_row = ApiKey.no_workspace_objects.create(
                provider="huggingface",
                organization=org,
                workspace=ws,
                key="placeholder",
            )
            ApiKey._base_manager.filter(pk=api_row.pk).update(
                key=legacy_api,
                config_json=legacy_cfg,
            )

            sec_row = SecretModel.no_workspace_objects.create(
                name="test-sec",
                organization=org,
                workspace=ws,
                key="placeholder",
            )
            SecretModel._base_manager.filter(pk=sec_row.pk).update(key=legacy_secret)

            custom_row = CustomAIModel.no_workspace_objects.create(
                user_model_id="acme-custom-model",
                provider="custom",
                input_token_cost=0.01,
                output_token_cost=0.02,
                organization=org,
                workspace=ws,
                key_config={},
            )
            CustomAIModel._base_manager.filter(pk=custom_row.pk).update(
                key_config=legacy_custom
            )

            # 1. --check sees 4 legacy leaves, 0 unreadable, 0 wrapped
            out = io.StringIO()
            call_command("model_hub_keys_at_rest", "--check", stdout=out)
            assert "4 legacy" in out.getvalue()
            assert "0 unreadable, 0 wrapped" in out.getvalue()

            # 2. --encrypt upgrades all 4 rows to enc:: tokens
            out = io.StringIO()
            call_command("model_hub_keys_at_rest", "--encrypt", stdout=out)
            assert "4 row(s) encrypted" in out.getvalue()

            enc_api = (
                ApiKey._base_manager.filter(pk=api_row.pk)
                .values_list("key", flat=True)
                .first()
            )
            enc_cfg = (
                ApiKey._base_manager.filter(pk=api_row.pk)
                .values_list("config_json", flat=True)
                .first()
            )
            enc_sec = (
                SecretModel._base_manager.filter(pk=sec_row.pk)
                .values_list("key", flat=True)
                .first()
            )
            enc_custom = (
                CustomAIModel._base_manager.filter(pk=custom_row.pk)
                .values_list("key_config", flat=True)
                .first()
            )

            assert enc_api is not None
            assert enc_cfg is not None
            assert enc_sec is not None
            assert enc_custom is not None
            assert key_at_rest.reveal(enc_api, "api") == "api-secret-value-1111"
            assert (
                key_at_rest.reveal(enc_cfg["secret_token"], "cfg")
                == "cfg-secret-value-2222"
            )
            assert key_at_rest.reveal(enc_sec, "sec") == "dataset-secret-value-3333"
            assert (
                key_at_rest.reveal(enc_custom["api_key"], "custom")
                == "custom-secret-value-4444"
            )

            # 3. Simulate a legacy-wrapped enc:: token -> --check fails, --repair-wrapped fixes with --confirm
            wrapped_token = _legacy_salted(enc_sec)
            SecretModel._base_manager.filter(pk=sec_row.pk).update(key=wrapped_token)

            with pytest.raises(CommandError, match="1 wrapped"):
                call_command("model_hub_keys_at_rest", "--check", stdout=io.StringIO())

            dry_out = io.StringIO()
            call_command("model_hub_keys_at_rest", "--repair-wrapped", stdout=dry_out)
            assert "1 wrapped row(s) found" in dry_out.getvalue()
            assert (
                SecretModel._base_manager.filter(pk=sec_row.pk)
                .values_list("key", flat=True)
                .first()
                == wrapped_token
            )

            fix_out = io.StringIO()
            call_command(
                "model_hub_keys_at_rest",
                "--repair-wrapped",
                "--confirm",
                stdout=fix_out,
            )
            assert "1 row(s) repaired" in fix_out.getvalue()
            repaired_sec = (
                SecretModel._base_manager.filter(pk=sec_row.pk)
                .values_list("key", flat=True)
                .first()
            )
            assert repaired_sec == enc_sec

            # 4. --to-legacy refuses without --confirm, reverts with --confirm
            with pytest.raises(CommandError, match="--confirm"):
                call_command("model_hub_keys_at_rest", "--to-legacy")

            rev_out = io.StringIO()
            call_command(
                "model_hub_keys_at_rest",
                "--to-legacy",
                "--confirm",
                stdout=rev_out,
            )
            assert "4 row(s) reverted" in rev_out.getvalue()
            reverted_api = (
                ApiKey._base_manager.filter(pk=api_row.pk)
                .values_list("key", flat=True)
                .first()
            )
            assert key_at_rest.read(reverted_api) == (
                key_at_rest.LEGACY,
                "api-secret-value-1111",
            )

    @pytest.mark.parametrize(
        "command", ["model_hub_keys_at_rest", "encrypt_provider_credentials"]
    )
    def test_a_key_saved_under_the_key_compose_supplied_stays_the_same(self, command):
        org, ws = org_with_workspace("Compose Key Org")
        stored = base64.b64encode(
            FORMER_COMPOSE_SECRET_KEY[:16].encode() + b"sk-from-v1.68"
        ).decode()
        with (
            patch.dict(os.environ, {"ENV_TYPE": "test"}, clear=False),
            override_settings(
                SECRET_KEY="5f" * 32,
                INTEGRATION_ENCRYPTION_KEY=Fernet.generate_key().decode(),
                INTEGRATION_ENCRYPTION_KEYS="",
                INTEGRATION_ENCRYPTION_KEY_EPHEMERAL=False,
                ENV_TYPE="test",
            ),
        ):
            os.environ.pop("INTEGRATION_ENCRYPTION_KEYS", None)
            row = ApiKey.no_workspace_objects.create(
                provider="openai", organization=org, workspace=ws, key="placeholder"
            )
            ApiKey._base_manager.filter(pk=row.pk).update(key=stored)
            assert ApiKey._base_manager.get(pk=row.pk).actual_key == "sk-from-v1.68"

            args = ["--encrypt"] if command == "model_hub_keys_at_rest" else []
            call_command(command, *args, stdout=io.StringIO())

            sealed = ApiKey._base_manager.get(pk=row.pk)
            assert sealed.key.startswith(key_at_rest.ENCRYPTED_PREFIX)
            assert sealed.actual_key == "sk-from-v1.68"
