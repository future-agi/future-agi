"""Tests for sealing OrgApiKey.secret_key at rest with rolling-deploy compatibility."""

from __future__ import annotations

import base64
import hashlib
from unittest.mock import patch

import pytest
from cryptography.fernet import Fernet
from django.db import connection
from rest_framework.exceptions import AuthenticationFailed
from rest_framework.test import APIClient, APIRequestFactory

from accounts.authentication import APIKeyAuthentication, LangfuseBasicAuthentication
from accounts.models.user import OrgApiKey
from accounts.services.org_api_key_secret import (
    ENCRYPTED_SECRET_PREFIX,
    SECRET_HASH_PREFIX,
    decrypt_secret_key,
    encrypt_secret_key,
    hash_org_api_secret,
    verify_org_api_secret_hash,
)
from mcp_server import mcp_app

pytestmark = pytest.mark.django_db


def _raw_secret_row(key_id):
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT secret_key, secret_key_hash FROM accounts_orgapikey WHERE id = %s",
            [key_id],
        )
        return cursor.fetchone()


def _write_legacy_row(key_id, value):
    with connection.cursor() as cursor:
        cursor.execute(
            "UPDATE accounts_orgapikey SET secret_key = %s, secret_key_hash = NULL WHERE id = %s",
            [value, key_id],
        )


def _assert_row_sealed(key_id, plaintext: str):
    raw_secret, raw_hash = _raw_secret_row(key_id)
    assert raw_secret.startswith(ENCRYPTED_SECRET_PREFIX)
    assert raw_secret != plaintext and plaintext not in raw_secret
    assert raw_hash and raw_hash.startswith(SECRET_HASH_PREFIX)
    assert verify_org_api_secret_hash(raw_hash, plaintext)
    return raw_secret, raw_hash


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
    def test_encrypt_decrypt_roundtrip_and_idempotency(self):
        plain = "sk-seal-roundtrip-secret-987654"
        sealed = encrypt_secret_key(plain)
        assert sealed != plain and plain not in sealed
        assert sealed.startswith(ENCRYPTED_SECRET_PREFIX)
        assert encrypt_secret_key(sealed) == sealed
        assert decrypt_secret_key(sealed) == plain
        assert decrypt_secret_key(plain) == plain
        assert decrypt_secret_key("") == ""
        assert decrypt_secret_key(None) is None

    def test_hash_and_verify_contract(self):
        secret = "user-secret-key-sample-0001"
        digest_a, digest_b = hash_org_api_secret(secret), hash_org_api_secret(secret)
        assert digest_a.startswith(SECRET_HASH_PREFIX) and digest_a != digest_b
        assert verify_org_api_secret_hash(digest_a, secret)
        assert verify_org_api_secret_hash(digest_b, secret)
        assert not verify_org_api_secret_hash(digest_a, secret + "x")
        assert not verify_org_api_secret_hash(digest_a, "")
        assert not verify_org_api_secret_hash("sha256$bad$hash", secret)
        assert not verify_org_api_secret_hash(f"s256${'a' * 31}${'b' * 64}", secret)
        assert not verify_org_api_secret_hash(f"s256${'a' * 32}${'B' * 64}", secret)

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
        raw_secret, _ = _assert_row_sealed(result["key_id"], raw_returned_secret)

        listed = auth_client.get(
            "/accounts/key/get_secret_keys/?search=Generated%20Sealed%20Key"
        )
        assert listed.status_code == 200
        row = listed.json()["result"]["table"][0]
        assert row["secret_key"] != raw_returned_secret and "*" in row["secret_key"]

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
        raw_before, hash_before = _raw_secret_row(key.id)
        digest = hashlib.sha256(f"{key.api_key}:{key.secret_key}".encode()).hexdigest()

        with patch("redis.Redis.from_url") as factory:
            with django_capture_on_commit_callbacks(execute=True):
                key.expires_at = None
                key.save(update_fields=["expires_at"])
            factory.return_value.__enter__.return_value.publish.assert_called_once_with(
                "fi:auth:revoke", digest
            )

        assert _raw_secret_row(key.id) == (raw_before, hash_before)


class TestOrgApiKeyRollingDeployCompatibility:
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
        assert _raw_secret_row(key.id) == (legacy_secret, None)
        _assert_rest_auth_works(loaded.api_key, legacy_secret, user.id)

        loaded.save()
        _assert_row_sealed(key.id, legacy_secret)
        assert OrgApiKey.no_workspace_objects.get(id=key.id).secret_key == legacy_secret
        _assert_rest_auth_works(loaded.api_key, legacy_secret, user.id)

    def test_undecryptable_ciphertext_without_hash_fails_closed(
        self, user, organization, workspace, auth_client
    ):
        key = OrgApiKey.no_workspace_objects.create(
            name="foreign-cipher-key",
            organization=organization,
            workspace=workspace,
            user=user,
            type="user",
        )
        foreign = ENCRYPTED_SECRET_PREFIX + Fernet(Fernet.generate_key()).encrypt(
            b'{"v":"stolen"}'
        ).decode("utf-8")
        _write_legacy_row(key.id, foreign)

        assert OrgApiKey.no_workspace_objects.get(id=key.id).secret_key == foreign
        for candidate in (foreign, "stolen"):
            _assert_rest_auth_fails(key.api_key, candidate)
        assert mcp_app._authenticate_and_set_context(key.api_key, foreign) is None

        listed = auth_client.get(
            "/accounts/key/get_secret_keys/?search=foreign-cipher-key"
        )
        assert listed.status_code == 200
        row = listed.json()["result"]["table"][0]
        assert row["secret_key"] != foreign and "stolen" not in row["secret_key"]
