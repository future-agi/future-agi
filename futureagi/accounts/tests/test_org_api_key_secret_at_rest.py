"""Tests for sealing, hashing, rotation, backfill, fail-closed reads, and revocation of OrgApiKey.secret_key."""

from __future__ import annotations

import base64
import hashlib
import json
from io import StringIO
from unittest.mock import patch

import pytest
from cryptography.fernet import Fernet
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.db.models import Value
from django.test import override_settings
from rest_framework.exceptions import AuthenticationFailed
from rest_framework.test import APIClient, APIRequestFactory

from accounts import api_secrets
from accounts.authentication import APIKeyAuthentication, LangfuseBasicAuthentication
from accounts.management.commands.seal_org_api_keys import seal_columns_present
from accounts.models.user import OrgApiKey
from accounts.services.org_api_key_secret import (
    ENCRYPTED_SECRET_PREFIX,
    SECRET_HASH_PREFIX,
    can_seal_secrets,
    decrypt_secret_key,
    encrypt_secret_key,
    has_api_secret_pepper,
    hash_org_api_secret,
    verify_org_api_secret_hash,
)
from agentcc.services.config_push import _inject_fi_credentials
from integrations.services.credentials import EncryptionKeyNotConfigured
from mcp_server import mcp_app
from tfc.management.commands.reconcile_oss_upgrade_data import (
    reconcile_all,
)
from tracer.services.collector_ingest import (
    get_or_create_export_credentials,
    resolve_system_emit_credentials,
    resolve_workspace_emit_credentials,
)

pytestmark = pytest.mark.django_db

GOLDEN_PEPPER = "golden-test-pepper-0123456789abcdef0123456789"
GOLDEN_RETIRED_PEPPER = "local-dev-only-api-secret-pepper-replace-me"
GOLDEN_SECRET = "my-user-secret-value-1234"
GOLDEN_CURRENT_HASH = "hmac-sha256$4bf18b81$9a0d3abb1ab165cf8c6c6f9d826d961ab181898faa4326a51403fdb3a1f83236"
GOLDEN_RETIRED_HASH = "hmac-sha256$8a8a999f$a79ed790c6c390d05e2d61d99a474b94c8123764fbb72cadf3651eab447c91ee"


def _raw_secret_row(key_id):
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT secret_key, secret_key_hash, secret_key_hint FROM accounts_orgapikey WHERE id = %s",
            [key_id],
        )
        return cursor.fetchone()


def _write_legacy_row(key_id, value, *, secret_hash=None, secret_hint=None):
    with connection.cursor() as cursor:
        cursor.execute(
            "UPDATE accounts_orgapikey SET secret_key = %s, secret_key_hash = %s, secret_key_hint = %s WHERE id = %s",
            [value, secret_hash, secret_hint, key_id],
        )


def _collected_revocations(conn):
    published = [tuple(c.args) for c in conn.publish.call_args_list]
    published.extend(
        tuple(c.args) for c in conn.pipeline.return_value.publish.call_args_list
    )
    set_calls = list(conn.set.call_args_list) + list(
        conn.pipeline.return_value.set.call_args_list
    )
    return published, set_calls


def _assert_row_sealed(key_id, plaintext: str):
    raw_secret, raw_hash, raw_hint = _raw_secret_row(key_id)
    assert raw_secret.startswith(ENCRYPTED_SECRET_PREFIX)
    assert raw_secret != plaintext and plaintext not in raw_secret
    assert raw_hash and raw_hash.startswith(SECRET_HASH_PREFIX)
    assert raw_hint == api_secrets.secret_hint(plaintext)
    assert verify_org_api_secret_hash(raw_hash, plaintext)
    return raw_secret, raw_hash, raw_hint


def _assert_rest_auth_works(api_key: str, secret_key: str, expected_user_id):
    factory = APIRequestFactory()
    hdr_req = factory.get(
        "/api/public/health", HTTP_X_API_KEY=api_key, HTTP_X_SECRET_KEY=secret_key
    )
    assert APIKeyAuthentication().authenticate(hdr_req)[0].id == expected_user_id

    basic = base64.b64encode(f"{api_key}:{secret_key}".encode()).decode("ascii")
    basic_req = factory.get("/api/public/health", HTTP_AUTHORIZATION=f"Basic {basic}")
    assert (
        LangfuseBasicAuthentication().authenticate(basic_req)[0].id == expected_user_id
    )


def _assert_rest_auth_fails(api_key: str, secret_key: str):
    req = APIRequestFactory().get(
        "/api/public/health", HTTP_X_API_KEY=api_key, HTTP_X_SECRET_KEY=secret_key
    )
    with pytest.raises(AuthenticationFailed):
        APIKeyAuthentication().authenticate(req)


class TestOrgApiKeySealedAtRest:
    def test_encrypt_decrypt_roundtrip_and_no_ciphertext_oracle(self):
        plain = "sk-seal-roundtrip-secret-987654"
        sealed = encrypt_secret_key(plain)
        assert sealed != plain and plain not in sealed
        assert sealed.startswith(ENCRYPTED_SECRET_PREFIX)
        assert decrypt_secret_key(sealed) == plain
        assert decrypt_secret_key(plain) == plain
        assert decrypt_secret_key("") == ""
        assert decrypt_secret_key(None) is None

        # Client/caller enc:: strings are wrapped as literal plaintext, never pasted as ciphertext.
        foreign = ENCRYPTED_SECRET_PREFIX + Fernet(Fernet.generate_key()).encrypt(
            b'{"v":"stolen"}'
        ).decode("utf-8")
        wrapped = encrypt_secret_key(foreign)
        assert wrapped != foreign
        assert decrypt_secret_key(wrapped) == foreign

    def test_golden_hmac_hash_and_retired_pepper_parity(self):
        with override_settings(
            API_SECRET_PEPPER=GOLDEN_PEPPER,
            API_SECRET_PEPPERS_RETIRED=GOLDEN_RETIRED_PEPPER,
            ENV_TYPE="production",
        ):
            digest = hash_org_api_secret(GOLDEN_SECRET)
            assert digest == GOLDEN_CURRENT_HASH
            assert verify_org_api_secret_hash(GOLDEN_CURRENT_HASH, GOLDEN_SECRET)
            assert verify_org_api_secret_hash(GOLDEN_RETIRED_HASH, GOLDEN_SECRET)
            assert not verify_org_api_secret_hash(digest, GOLDEN_SECRET + "x")
            assert not verify_org_api_secret_hash(digest, "")
            assert not verify_org_api_secret_hash(
                f"s256${'a' * 32}${'b' * 64}", GOLDEN_SECRET
            )
            assert not verify_org_api_secret_hash(
                f"hmac-sha256$short${'a' * 64}", GOLDEN_SECRET
            )
            assert not verify_org_api_secret_hash(
                f"hmac-sha256$4bf18b81${'A' * 64}", GOLDEN_SECRET
            )

        with override_settings(
            API_SECRET_PEPPER=GOLDEN_PEPPER,
            API_SECRET_PEPPERS_RETIRED="",
            ENV_TYPE="production",
        ):
            assert not verify_org_api_secret_hash(GOLDEN_RETIRED_HASH, GOLDEN_SECRET)

        with override_settings(
            API_SECRET_PEPPER="too-short",
            ENV_TYPE="production",
        ):
            with pytest.raises(api_secrets.ApiSecretConfigError):
                hash_org_api_secret(GOLDEN_SECRET)

    def test_create_stores_sealed_secret_and_reads_plaintext_roundtrip(
        self, user, organization, workspace
    ):
        key = OrgApiKey.no_workspace_objects.create(
            name="sealed-user-key",
            organization=organization,
            workspace=workspace,
            user=user,
            type="user",
        )
        plaintext = key.secret_key
        assert plaintext and not plaintext.startswith(ENCRYPTED_SECRET_PREFIX)
        _assert_row_sealed(key.id, plaintext)

        qs = OrgApiKey.no_workspace_objects.filter(id=key.id)
        assert qs.get().secret_key == plaintext
        assert list(qs.values_list("secret_key", flat=True)) == [plaintext]
        assert list(
            qs.only("id", "secret_key").values_list("secret_key", flat=True)
        ) == [plaintext]

        _assert_rest_auth_works(key.api_key, plaintext, user.id)
        ctx = mcp_app._authenticate_and_set_context(key.api_key, plaintext)
        assert ctx is not None and ctx.user.id == user.id

    def test_caller_supplied_enc_string_is_sealed_not_oracle(
        self, user, organization, workspace
    ):
        other = OrgApiKey.no_workspace_objects.create(
            name="victim-key",
            organization=organization,
            workspace=workspace,
            user=user,
            type="system",
        )
        victim_cipher, _, _ = _assert_row_sealed(other.id, other.secret_key)

        copy_key = OrgApiKey.no_workspace_objects.create(
            name="oracle-attempt",
            organization=organization,
            workspace=workspace,
            user=user,
            type="user",
            secret_key=victim_cipher,
        )
        raw_secret, _, _ = _assert_row_sealed(copy_key.id, victim_cipher)
        assert raw_secret != victim_cipher
        assert (
            OrgApiKey.no_workspace_objects.get(id=copy_key.id).secret_key
            == victim_cipher
        )
        _assert_rest_auth_works(copy_key.api_key, victim_cipher, user.id)
        _assert_rest_auth_fails(copy_key.api_key, other.secret_key)

    def test_generated_user_key_endpoint_seals_in_db_and_authenticates(
        self, auth_client, user
    ):
        resp = auth_client.post(
            "/accounts/key/generate_secret_key/",
            {"key_name": "Generated Sealed Key"},
            format="json",
        )
        assert resp.status_code == 200
        result = resp.json()["result"]
        raw_returned_secret = result["secret_key"]
        raw_secret, _, _ = _assert_row_sealed(result["key_id"], raw_returned_secret)

        listed = auth_client.get(
            "/accounts/key/get_secret_keys/?search=Generated%20Sealed%20Key"
        )
        assert listed.status_code == 200
        row = listed.json()["result"]["table"][0]
        assert row["secret_key"] == api_secrets.secret_hint(raw_returned_secret)

        _assert_rest_auth_works(result["api_key"], raw_returned_secret, user.id)
        client = APIClient()
        client.credentials(
            HTTP_X_API_KEY=result["api_key"], HTTP_X_SECRET_KEY=raw_returned_secret
        )
        assert client.get("/accounts/user-info/").status_code == 200
        _assert_rest_auth_fails(result["api_key"], raw_secret)

    def test_orm_update_bulk_create_and_bulk_update_seal_and_sync_hash(
        self, user, organization, workspace
    ):
        first, second = OrgApiKey.no_workspace_objects.bulk_create(
            [
                OrgApiKey(
                    name=f"bulk-{idx}",
                    organization=organization,
                    workspace=workspace,
                    user=user,
                    type="user",
                    secret_key=f"bulk-secret-{idx}-plain",
                )
                for idx in (1, 2)
            ]
        )
        for obj, expected in (
            (first, "bulk-secret-1-plain"),
            (second, "bulk-secret-2-plain"),
        ):
            _assert_row_sealed(obj.id, expected)
            _assert_rest_auth_works(obj.api_key, expected, user.id)

        first.secret_key = "bulk-updated-secret-1"
        second.secret_key = "bulk-updated-secret-2"
        OrgApiKey.no_workspace_objects.bulk_update([first, second], ["secret_key"])
        for obj, expected in (
            (first, "bulk-updated-secret-1"),
            (second, "bulk-updated-secret-2"),
        ):
            _assert_row_sealed(obj.id, expected)
            _assert_rest_auth_works(obj.api_key, expected, user.id)

        OrgApiKey.no_workspace_objects.filter(pk=first.pk).update(
            secret_key="queryset-updated-secret-1"
        )
        _assert_row_sealed(first.id, "queryset-updated-secret-1")
        _assert_rest_auth_works(first.api_key, "queryset-updated-secret-1", user.id)
        _assert_rest_auth_fails(first.api_key, "bulk-updated-secret-1")

        # Stale-hash / expression guards on QuerySet.update.
        with pytest.raises(ValueError, match="SQL expression"):
            OrgApiKey.no_workspace_objects.filter(pk=first.pk).update(
                secret_key=Value("expr-secret")
            )
        with pytest.raises(ValueError, match="non-empty plaintext"):
            OrgApiKey.no_workspace_objects.filter(pk=first.pk).update(secret_key="")

    def test_partial_save_without_secret_key_preserves_seal_and_revocation(
        self, user, organization, workspace, django_capture_on_commit_callbacks
    ):
        key = OrgApiKey.no_workspace_objects.create(
            name="partial-save-sealed",
            organization=organization,
            workspace=workspace,
            user=user,
            type="user",
        )
        raw_before, hash_before, hint_before = _raw_secret_row(key.id)
        digest = hashlib.sha256(f"{key.api_key}:{key.secret_key}".encode()).hexdigest()
        api_key_token = api_secrets.revocation_payloads(key.api_key)[0]

        with patch("redis.Redis.from_url") as factory:
            with django_capture_on_commit_callbacks(execute=True):
                key.expires_at = None
                key.save(update_fields=["expires_at"])
            published, _ = _collected_revocations(
                factory.return_value.__enter__.return_value
            )
            assert set(published) == {
                ("fi:auth:revoke", api_key_token),
                ("fi:auth:revoke", digest),
            }

        assert _raw_secret_row(key.id) == (raw_before, hash_before, hint_before)


class TestOrgApiKeyEphemeralAndMissingKeySafety:
    def test_ephemeral_local_key_never_seals_and_survives_restart(
        self, user, organization, workspace
    ):
        with override_settings(
            ENV_TYPE="local",
            INTEGRATION_ENCRYPTION_KEY_EPHEMERAL=True,
            API_SECRET_PEPPER=GOLDEN_PEPPER,
        ):
            key = OrgApiKey.no_workspace_objects.create(
                name="ephemeral-no-seal",
                organization=organization,
                workspace=workspace,
                user=user,
                type="user",
            )
            plaintext = key.secret_key
            raw_secret, raw_hash, raw_hint = _raw_secret_row(key.id)
            assert raw_secret == plaintext
            assert not raw_secret.startswith(ENCRYPTED_SECRET_PREFIX)
            assert raw_hash and verify_org_api_secret_hash(raw_hash, plaintext)
            assert raw_hint == api_secrets.secret_hint(plaintext)

            with pytest.raises(EncryptionKeyNotConfigured):
                encrypt_secret_key("abc", strict=True)
            with pytest.raises(EncryptionKeyNotConfigured):
                encrypt_secret_key("enc::attacker")
            with pytest.raises(CommandError):
                call_command("seal_org_api_keys")

        # Simulate process restart with another ephemeral throwaway key: key remains readable and authenticable.
        with override_settings(
            ENV_TYPE="local",
            INTEGRATION_ENCRYPTION_KEY=Fernet.generate_key().decode(),
            INTEGRATION_ENCRYPTION_KEY_EPHEMERAL=True,
            API_SECRET_PEPPER=GOLDEN_PEPPER,
        ):
            reloaded = OrgApiKey.no_workspace_objects.get(id=key.id)
            assert reloaded.secret_key == plaintext
            _assert_rest_auth_works(key.api_key, plaintext, user.id)

    def test_missing_encryption_key_in_production_leaves_legacy_readable(
        self, user, organization, workspace
    ):
        with override_settings(
            ENV_TYPE="production",
            INTEGRATION_ENCRYPTION_KEY="",
            INTEGRATION_ENCRYPTION_KEYS="",
            INTEGRATION_ENCRYPTION_PREVIOUS_KEYS="",
            INTEGRATION_ENCRYPTION_KEY_EPHEMERAL=False,
            API_SECRET_PEPPER="",
        ):
            key = OrgApiKey.no_workspace_objects.create(
                name="prod-unconfigured",
                organization=organization,
                workspace=workspace,
                user=user,
                type="user",
            )
            plaintext = key.secret_key
            raw_secret, raw_hash, raw_hint = _raw_secret_row(key.id)
            assert raw_secret == plaintext
            assert raw_hash is None
            assert raw_hint == api_secrets.secret_hint(plaintext)
            _assert_rest_auth_works(key.api_key, plaintext, user.id)

            with pytest.raises(CommandError):
                call_command("seal_org_api_keys")

        with override_settings(
            INTEGRATION_ENCRYPTION_KEY="not-a-valid-fernet-key",
            INTEGRATION_ENCRYPTION_KEYS="",
            INTEGRATION_ENCRYPTION_KEY_EPHEMERAL=False,
        ):
            with pytest.raises(EncryptionKeyNotConfigured):
                encrypt_secret_key("plain-secret")


class TestOrgApiKeyFailClosedAndRevocation:
    def test_legacy_plaintext_row_reads_and_authenticates_and_seals_on_save(
        self, user, organization, workspace
    ):
        key = OrgApiKey.no_workspace_objects.create(
            name="legacy-rolling-key",
            organization=organization,
            workspace=workspace,
            user=user,
            type="user",
        )
        legacy_secret = "legacy-unsealed-secret-42"
        _write_legacy_row(key.id, legacy_secret)

        loaded = OrgApiKey.no_workspace_objects.get(id=key.id)
        assert loaded.secret_key == legacy_secret and loaded.secret_key_hash is None
        _assert_rest_auth_works(loaded.api_key, legacy_secret, user.id)
        ctx = mcp_app._authenticate_and_set_context(loaded.api_key, legacy_secret)
        assert ctx is not None and ctx.user.id == user.id

        for enabled in (False, True):
            loaded.enabled = enabled
            loaded.save(update_fields=["enabled"])
        assert _raw_secret_row(key.id) == (legacy_secret, None, None)
        _assert_rest_auth_works(loaded.api_key, legacy_secret, user.id)

        loaded.save()
        _assert_row_sealed(key.id, legacy_secret)
        assert OrgApiKey.no_workspace_objects.get(id=key.id).secret_key == legacy_secret
        _assert_rest_auth_works(loaded.api_key, legacy_secret, user.id)

    def test_unhashed_encrypted_row_fails_closed_matching_go(
        self, user, organization, workspace
    ):
        # Row encrypted under active key but missing secret_key_hash must fail closed (matching fi-collector).
        key = OrgApiKey.no_workspace_objects.create(
            name="enc-without-hash",
            organization=organization,
            workspace=workspace,
            user=user,
            type="user",
        )
        plain = key.secret_key
        raw_enc, _, raw_hint = _raw_secret_row(key.id)
        _write_legacy_row(key.id, raw_enc, secret_hash=None, secret_hint=raw_hint)

        _assert_rest_auth_fails(key.api_key, plain)
        assert mcp_app._authenticate_and_set_context(key.api_key, plain) is None

    def test_undecryptable_ciphertext_fails_closed_for_all_readers_and_preserves_metadata_save(
        self, user, organization, workspace, auth_client
    ):
        from model_hub import utils as model_hub_utils

        sys_key = OrgApiKey.no_workspace_objects.create(
            name="system_org_key",
            organization=organization,
            user=None,
            type="system",
        )
        ingest_key = OrgApiKey.no_workspace_objects.create(
            name="ingest-corrupted",
            organization=organization,
            workspace=workspace,
            user=None,
            simulation_agent_id=user.id,
            type="ingest",
        )
        ws_emit_key = OrgApiKey.no_workspace_objects.create(
            name="platform_emit_key",
            organization=organization,
            workspace=workspace,
            user=None,
            type="platform_emit",
        )
        user_key = OrgApiKey.no_workspace_objects.create(
            name="foreign-cipher-key",
            organization=organization,
            workspace=workspace,
            user=user,
            type="user",
        )
        foreign = ENCRYPTED_SECRET_PREFIX + Fernet(Fernet.generate_key()).encrypt(
            b'{"v":"stolen-secret-value"}'
        ).decode("utf-8")
        expected_hint = "user****hint"

        for k in (sys_key, ingest_key, ws_emit_key, user_key):
            _write_legacy_row(
                k.id,
                foreign,
                secret_hash=GOLDEN_CURRENT_HASH,
                secret_hint=expected_hint,
            )

        reloaded = OrgApiKey.no_workspace_objects.get(id=user_key.id)
        assert reloaded.secret_key is None
        assert decrypt_secret_key(foreign) is None

        # Metadata save on an unreadable row preserves ciphertext/hash/hint and does not generate a new secret.
        reloaded.name = "renamed-unreadable"
        reloaded.save()
        assert _raw_secret_row(user_key.id) == (
            foreign,
            GOLDEN_CURRENT_HASH,
            expected_hint,
        )

        # Auth still refuses the raw ciphertext.
        _assert_rest_auth_fails(user_key.api_key, foreign)
        assert mcp_app._authenticate_and_set_context(user_key.api_key, foreign) is None

        # Listed keys surface the hint and never raw ciphertext or None.
        listed = auth_client.get(
            "/accounts/key/get_secret_keys/?search=renamed-unreadable"
        )
        assert listed.status_code == 200
        row = listed.json()["result"]["table"][0]
        assert row["secret_key"] == expected_hint

        # GetKeysView fails closed (500) rather than returning ciphertext or null.
        from django.urls import reverse

        get_sys = auth_client.get(reverse("user-api-keys"))
        assert get_sys.status_code == 500
        assert foreign not in get_sys.content.decode()

        # config_push does not inject unreadable credentials.
        checks = {"futureagi-eval": {"enabled": True, "config": {}}}
        with override_settings(BASE_URL="http://localhost:8000"):
            _inject_fi_credentials(checks, str(organization.id))
        assert "secret_key" not in checks["futureagi-eval"]["config"]

        # collector_ingest readers return None when secret cannot be decrypted.
        assert (
            resolve_system_emit_credentials(str(organization.id), str(workspace.id))
            is None
        )
        assert (
            resolve_workspace_emit_credentials(str(organization.id), str(workspace.id))
            is None
        )
        assert (
            get_or_create_export_credentials(
                organization_id=str(organization.id),
                workspace_id=str(workspace.id),
                agent_definition_id=user.id,
            )
            is None
        )

        # Websocket relay returns error without sending ciphertext in X-Secret-Key.
        with patch("model_hub.utils.requests.post") as mock_post:
            res = model_hub_utils.call_websocket(
                organization_id=organization.id, message="hi", send_to_uuid=False
            )
        assert res["status"] == "error"
        mock_post.assert_not_called()

    def test_corrupted_ciphertext_key_revokes_via_api_key_token(
        self,
        auth_client,
        user,
        organization,
        workspace,
        django_capture_on_commit_callbacks,
    ):
        key = OrgApiKey.no_workspace_objects.create(
            name="corrupted-revoke-target",
            organization=organization,
            workspace=workspace,
            user=user,
            type="user",
        )
        foreign = ENCRYPTED_SECRET_PREFIX + Fernet(Fernet.generate_key()).encrypt(
            b'{"v":"unreadable"}'
        ).decode("utf-8")
        _write_legacy_row(
            key.id, foreign, secret_hash=GOLDEN_CURRENT_HASH, secret_hint="unre****able"
        )
        expected_token = api_secrets.revocation_payloads(key.api_key)[0]

        with patch("redis.Redis.from_url") as factory:
            with django_capture_on_commit_callbacks(execute=True):
                resp = auth_client.post(
                    "/accounts/key/disable_key/",
                    {"key_id": str(key.id)},
                    format="json",
                )
            assert resp.status_code == 200
            published, _ = _collected_revocations(
                factory.return_value.__enter__.return_value
            )
            assert ("fi:auth:revoke", expected_token) in published
            assert all(foreign not in payload for _, payload in published)


class TestOrgApiKeyBackfillAndRollbackCommand:
    def test_seal_command_status_backfill_rehash_and_reverse_unseal(
        self, user, organization, workspace
    ):
        legacy_key = OrgApiKey.no_workspace_objects.create(
            name="cmd-legacy",
            organization=organization,
            workspace=workspace,
            user=user,
            type="user",
        )
        legacy_secret = "cmd-legacy-secret-value-01"
        _write_legacy_row(legacy_key.id, legacy_secret)

        retired_key = OrgApiKey.no_workspace_objects.create(
            name="cmd-retired",
            organization=organization,
            workspace=workspace,
            user=user,
            type="user",
            secret_key=GOLDEN_SECRET,
        )
        raw_retired_enc, _, _ = _raw_secret_row(retired_key.id)
        _write_legacy_row(
            retired_key.id,
            raw_retired_enc,
            secret_hash=GOLDEN_RETIRED_HASH,
            secret_hint=None,
        )

        with override_settings(
            API_SECRET_PEPPER=GOLDEN_PEPPER,
            API_SECRET_PEPPERS_RETIRED=GOLDEN_RETIRED_PEPPER,
            ENV_TYPE="production",
        ):
            status_out = StringIO()
            call_command("seal_org_api_keys", "--status", stdout=status_out)
            counts = json.loads(status_out.getvalue())
            assert counts["legacy_plaintext"] == 1
            assert counts["rehash_needed"] >= 1
            assert counts["missing_hint"] >= 1

            run_out = StringIO()
            call_command("seal_org_api_keys", "--batch-size", "1", stdout=run_out)
            run_summary = json.loads(run_out.getvalue())
            assert run_summary["sealed"] == 1
            assert run_summary["undecryptable"] == 0

            _assert_row_sealed(legacy_key.id, legacy_secret)
            _, updated_retired_hash, updated_retired_hint = _raw_secret_row(
                retired_key.id
            )
            assert updated_retired_hash == GOLDEN_CURRENT_HASH
            assert updated_retired_hint == api_secrets.secret_hint(GOLDEN_SECRET)

            # Second run is strictly idempotent.
            second_out = StringIO()
            call_command("seal_org_api_keys", stdout=second_out)
            second_summary = json.loads(second_out.getvalue())
            assert second_summary["status"] == "clean"
            assert second_summary["updated"] == 0

            # Reverse restores readable plaintext before downgrade of migration 0044.
            reverse_out = StringIO()
            call_command(
                "seal_org_api_keys",
                "--reverse",
                "--batch-size",
                "1",
                stdout=reverse_out,
            )
            rev_summary = json.loads(reverse_out.getvalue())
            assert rev_summary["status"] == "unsealed"
            assert rev_summary["unsealed"] >= 2

            raw_legacy_after, legacy_hash_after, _ = _raw_secret_row(legacy_key.id)
            raw_retired_after, retired_hash_after, _ = _raw_secret_row(retired_key.id)
            assert raw_legacy_after == legacy_secret
            assert raw_retired_after == GOLDEN_SECRET
            assert legacy_hash_after is None
            assert retired_hash_after is None

        # `helm rollback` deletes a generated pepper and the next upgrade makes
        # another one: the keys must work before its post-rollout step hashes them.
        with override_settings(
            API_SECRET_PEPPER="another-pepper-after-the-next-upgrade-0123456789",
            API_SECRET_PEPPERS_RETIRED="",
            ENV_TYPE="production",
        ):
            _assert_rest_auth_works(legacy_key.api_key, legacy_secret, user.id)
            _assert_rest_auth_works(retired_key.api_key, GOLDEN_SECRET, user.id)
            _assert_rest_auth_fails(legacy_key.api_key, GOLDEN_SECRET)

            # A plaintext row that still has a hash loses it too.
            _write_legacy_row(
                legacy_key.id, legacy_secret, secret_hash=GOLDEN_RETIRED_HASH
            )
            again_out = StringIO()
            call_command("seal_org_api_keys", "--reverse", stdout=again_out)
            assert json.loads(again_out.getvalue()) == {
                "status": "clean",
                "undecryptable": 0,
                "unsealed": 0,
            }
            assert _raw_secret_row(legacy_key.id)[:2] == (legacy_secret, None)

        # A Helm rollback puts back a Secret without the pepper, so the next
        # upgrade makes another one: the keys work with it before the job of
        # that upgrade seals them again.
        with override_settings(
            API_SECRET_PEPPER="another-pepper-0123456789abcdef0123456789",
            API_SECRET_PEPPERS_RETIRED="",
            ENV_TYPE="production",
        ):
            _assert_rest_auth_works(legacy_key.api_key, legacy_secret, user.id)
            _assert_rest_auth_works(retired_key.api_key, GOLDEN_SECRET, user.id)

    def test_reconcile_org_api_keys_skips_ephemeral_and_seals_when_persistent(
        self, user, organization, workspace
    ):
        key = OrgApiKey.no_workspace_objects.create(
            name="reconcile-legacy",
            organization=organization,
            workspace=workspace,
            user=user,
            type="user",
        )
        legacy_secret = "reconcile-secret-value-01"
        _write_legacy_row(key.id, legacy_secret)

        with override_settings(
            ENV_TYPE="local",
            INTEGRATION_ENCRYPTION_KEY_EPHEMERAL=True,
        ):
            skipped = reconcile_all(phase="post-rollout")
            assert skipped["org_api_keys"]["status"] == "skipped_ephemeral_key"
            assert _raw_secret_row(key.id)[0] == legacy_secret

        sealed = reconcile_all(phase="post-rollout")
        assert sealed["org_api_keys"]["status"] == "sealed"
        _assert_row_sealed(key.id, legacy_secret)

    def test_local_env_without_pepper_never_derives_secret_key_hash_and_stays_plaintext(
        self, monkeypatch, user, organization, workspace
    ):
        monkeypatch.setenv("ENV_TYPE", "local")
        with override_settings(
            ENV_TYPE="local",
            API_SECRET_PEPPER="",
            API_SECRET_PEPPERS_RETIRED="",
            INTEGRATION_ENCRYPTION_KEY_EPHEMERAL=False,
        ):
            with pytest.raises(api_secrets.ApiSecretConfigError):
                api_secrets.peppers()
            assert not has_api_secret_pepper()
            assert not can_seal_secrets()
            assert not verify_org_api_secret_hash(GOLDEN_CURRENT_HASH, GOLDEN_SECRET)

            created = OrgApiKey.no_workspace_objects.create(
                name="local-no-pepper-created",
                organization=organization,
                workspace=workspace,
                user=user,
                type="user",
                secret_key=GOLDEN_SECRET,
            )
            raw_secret, raw_hash, raw_hint = _raw_secret_row(created.id)
            assert raw_secret == GOLDEN_SECRET
            assert not raw_secret.startswith(ENCRYPTED_SECRET_PREFIX)
            assert raw_hash is None
            assert raw_hint == api_secrets.secret_hint(GOLDEN_SECRET)

            created.name = "local-no-pepper-saved"
            created.save()
            assert _raw_secret_row(created.id) == (
                GOLDEN_SECRET,
                None,
                api_secrets.secret_hint(GOLDEN_SECRET),
            )
            _assert_rest_auth_works(created.api_key, GOLDEN_SECRET, user.id)
            ctx = mcp_app._authenticate_and_set_context(created.api_key, GOLDEN_SECRET)
            assert ctx is not None and ctx.user.id == user.id

        with override_settings(
            ENV_TYPE="local",
            API_SECRET_PEPPER=GOLDEN_PEPPER,
            API_SECRET_PEPPERS_RETIRED="",
            INTEGRATION_ENCRYPTION_KEY_EPHEMERAL=False,
        ):
            assert has_api_secret_pepper()
            assert can_seal_secrets()
            reloaded = OrgApiKey.no_workspace_objects.get(id=created.id)
            reloaded.save()
            _, explicit_hash, explicit_hint = _assert_row_sealed(
                created.id, GOLDEN_SECRET
            )
            assert explicit_hash == GOLDEN_CURRENT_HASH
            assert explicit_hint == api_secrets.secret_hint(GOLDEN_SECRET)
            _assert_rest_auth_works(created.api_key, GOLDEN_SECRET, user.id)


SEAL_MIGRATION = ("accounts", "0044_orgapikey_seal_secret_key")


def _prepare_seal_migration():
    """The seal migration and the project state it starts from. Read only."""
    executor = MigrationExecutor(connection)
    migration = executor.loader.graph.nodes[SEAL_MIGRATION]
    before = executor.loader.project_state(SEAL_MIGRATION, at_end=False)
    return before, migration


def _unapply_seal_migration(before, migration):
    """Reverse the migration that adds the seal columns, and only that one.

    ``migrate accounts 0043`` would also undo every migration that came after
    it, in every app, which takes over twenty minutes on a full schema and has
    killed a CI worker. What this test needs is the columns gone, so it runs
    that one migration's reverse and leaves the others recorded as applied."""
    MigrationExecutor(connection).unapply_migration(before, migration)


def _reapply_seal_migration(before, migration):
    """Put the migration back, whatever state a failed reverse left behind: add
    the columns only when they are gone, and record it only when it is not."""
    executor = MigrationExecutor(connection)
    if not seal_columns_present():
        executor.apply_migration(before, migration)
    elif SEAL_MIGRATION not in executor.loader.applied_migrations:
        executor.apply_migration(before, migration, fake=True)


def _unapplied_migrations():
    """Migrations of the graph that are not recorded as applied. The tests that
    run next on this database need it empty."""
    executor = MigrationExecutor(connection)
    return sorted(
        set(executor.loader.graph.nodes) - set(executor.loader.applied_migrations)
    )


@pytest.mark.django_db(transaction=True)
def test_reverse_migrate_accounts_0044_seal_skips_reconcile_cleanly_in_all_phase(
    monkeypatch, user, organization, workspace
):
    """With the seal columns gone, the reconcile step skips the API keys and
    leaves their stored secrets as they were; the migration is put back after.

    If a run is killed between the reverse and the restore, a database kept for
    reuse (``--reuse-db``) is left without the seal columns and with migration
    0044 not recorded, and the next run stops with an inconsistent migration
    history. Rebuild that database with ``bin/test ... --create-db``."""
    key = OrgApiKey.no_workspace_objects.create(
        name="reverse-migrate-key",
        organization=organization,
        workspace=workspace,
        user=user,
        type="user",
    )
    plain = key.secret_key
    _assert_row_sealed(key.id, plain)

    call_command("seal_org_api_keys", "--reverse")
    assert _raw_secret_row(key.id)[0] == plain

    monkeypatch.setenv("FI_UPGRADE_RECONCILE_PHASE", "all")
    assert _unapplied_migrations() == []
    before, migration = _prepare_seal_migration()
    try:
        _unapply_seal_migration(before, migration)
        assert _unapplied_migrations() == [SEAL_MIGRATION]
        assert not seal_columns_present()
        summary = reconcile_all()
        assert summary["phase"] == "all"
        assert summary["org_api_keys"] == {
            "sealed": 0,
            "updated": 0,
            "status": "skipped_schema_not_migrated",
        }
        # Run again after the columns are gone, it finds nothing to do.
        reverse_out = StringIO()
        call_command("seal_org_api_keys", "--reverse", stdout=reverse_out)
        assert json.loads(reverse_out.getvalue())["status"] == "clean"
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT secret_key FROM accounts_orgapikey WHERE id = %s",
                [key.id],
            )
            assert cursor.fetchone()[0] == plain
    finally:
        _reapply_seal_migration(before, migration)
        key.delete()
        assert seal_columns_present()
        assert _unapplied_migrations() == []
        MigrationExecutor(connection).loader.check_consistent_history(connection)


@pytest.mark.django_db
def test_seal_org_api_keys_check_gate_fails_on_pending_rows_and_passes_after_seal(
    user, organization, workspace
):
    """--status --check fails closed on plaintext/unhashed/retired rows and passes once sealed."""
    legacy_key = OrgApiKey.no_workspace_objects.create(
        name="check-gate-legacy",
        organization=organization,
        workspace=workspace,
        user=user,
        type="user",
    )
    retired_key = OrgApiKey.no_workspace_objects.create(
        name="check-gate-retired",
        organization=organization,
        workspace=workspace,
        user=user,
        type="user",
    )
    legacy_secret = "fi_legacy_check_gate_secret_999"
    _write_legacy_row(legacy_key.id, legacy_secret, secret_hash=None, secret_hint=None)
    _write_legacy_row(
        retired_key.id,
        encrypt_secret_key(GOLDEN_SECRET, strict=True),
        secret_hash=GOLDEN_RETIRED_HASH,
        secret_hint=api_secrets.secret_hint(GOLDEN_SECRET),
    )

    with override_settings(
        API_SECRET_PEPPER=GOLDEN_PEPPER,
        API_SECRET_PEPPERS_RETIRED=GOLDEN_RETIRED_PEPPER,
        ENV_TYPE="production",
    ):
        before_out = StringIO()
        with pytest.raises(CommandError, match="legacy_plaintext=1"):
            call_command("seal_org_api_keys", "--status", "--check", stdout=before_out)
        before_counts = json.loads(before_out.getvalue())
        assert before_counts["legacy_plaintext"] == 1
        assert before_counts["rehash_needed"] >= 1

        call_command("seal_org_api_keys", "--batch-size", "1")

        after_out = StringIO()
        call_command("seal_org_api_keys", "--status", "--check", stdout=after_out)
        after_counts = json.loads(after_out.getvalue())
        assert after_counts["legacy_plaintext"] == 0
        assert after_counts["missing_hash"] == 0
        assert after_counts["rehash_needed"] == 0
        assert after_counts["missing_hint"] == 0
        assert after_counts["undecryptable"] == 0


@pytest.mark.django_db
def test_seal_org_api_keys_check_gate_pepper_rules_and_reverse_rejection(
    user, organization, workspace
):
    """--check passes when pepper is unset, fails on short pepper, and rejects --reverse."""
    with override_settings(API_SECRET_PEPPER="", API_SECRET_PEPPERS_RETIRED=""):
        out = StringIO()
        call_command("seal_org_api_keys", "--check", stdout=out)
        assert "total" in json.loads(out.getvalue())

    with override_settings(API_SECRET_PEPPER="too-short-pepper"):
        with pytest.raises(CommandError, match="at least 32"):
            call_command("seal_org_api_keys", "--check")

    with pytest.raises(CommandError, match="--reverse"):
        call_command("seal_org_api_keys", "--check", "--reverse")


@pytest.mark.django_db
def test_seal_org_api_keys_backfill_rescans_row_inserted_behind_cursor(
    monkeypatch, user, organization, workspace
):
    """run_backfill re-scans when a concurrent writer inserts/unseals behind the cursor."""
    from accounts.management.commands import seal_org_api_keys as cmd_mod

    first = OrgApiKey.no_workspace_objects.create(
        name="rescan-first",
        organization=organization,
        workspace=workspace,
        user=user,
        type="user",
    )
    second = OrgApiKey.no_workspace_objects.create(
        name="rescan-second",
        organization=organization,
        workspace=workspace,
        user=user,
        type="user",
    )
    _write_legacy_row(
        second.id, "fi_rescan_second_plain", secret_hash=None, secret_hint=None
    )

    real_pass = cmd_mod._run_backfill_pass
    calls = {"n": 0}

    def _pass_with_late_write(*, batch_size, using):
        calls["n"] += 1
        result = real_pass(batch_size=batch_size, using=using)
        if calls["n"] == 1:
            # Simulate an older pod writing a plaintext row behind the cursor.
            _write_legacy_row(
                first.id, "fi_rescan_first_plain", secret_hash=None, secret_hint=None
            )
        return result

    monkeypatch.setattr(cmd_mod, "_run_backfill_pass", _pass_with_late_write)

    with override_settings(
        API_SECRET_PEPPER=GOLDEN_PEPPER,
        API_SECRET_PEPPERS_RETIRED="",
        ENV_TYPE="production",
    ):
        summary = cmd_mod.run_backfill(batch_size=1)
        assert summary["sealed"] == 2
        assert calls["n"] == 3  # pass 1 seals second, pass 2 seals first, pass 3 clean
        _assert_row_sealed(first.id, "fi_rescan_first_plain")
        _assert_row_sealed(second.id, "fi_rescan_second_plain")


def test_seal_org_api_keys_check_allowed_by_mutation_guard():
    """Read-only --check / --status --check pass the startup guard; mutating forms stay blocked."""
    from model_hub.apps import guarded_management_command

    assert (
        guarded_management_command(["manage.py", "seal_org_api_keys", "--check"])
        is None
    )
    assert (
        guarded_management_command(
            [
                "manage.py",
                "seal_org_api_keys",
                "--status",
                "--check",
                "--batch-size",
                "100",
            ]
        )
        is None
    )
    assert (
        guarded_management_command(
            ["manage.py", "seal_org_api_keys", "--check", "--reverse"]
        )
        == "seal_org_api_keys"
    )
    assert (
        guarded_management_command(["manage.py", "seal_org_api_keys"])
        == "seal_org_api_keys"
    )
