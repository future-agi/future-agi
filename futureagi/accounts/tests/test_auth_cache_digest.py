"""Regression tests ensuring auth token caches store SHA-256 digests, never raw tokens."""

from __future__ import annotations

from datetime import timedelta
from unittest.mock import patch

import pytest
from django.core.cache import cache
from django.utils import timezone
from rest_framework import status

from accounts.authentication import (
    access_token_cache_digest,
    decode_token,
    decrypt_message,
    generate_encrypted_message,
)
from accounts.models.auth_token import (
    OAUTH_GOOGLE_ORIGIN,
    AuthToken,
    AuthTokenType,
)
from accounts.services.token_service import issue_tokens
from saml2_auth.views import _issue_oauth_access_token
from tfc.utils.redis_serializer import SignedSafeCacheSerializer


def _assert_old_pods_see_a_cache_miss(entry):
    """Every session entry this release writes is stored behind the prefix that
    v1.67.0 and older read as a cache miss (see SignedSafeCacheSerializer)."""
    assert SignedSafeCacheSerializer({}).dumps(entry).startswith(b"N.v2:hmac:")


def _make_access_token(user):
    row = AuthToken.objects.create(
        user=user,
        auth_type=AuthTokenType.ACCESS.value,
        is_active=True,
        last_used_at=timezone.now() - timedelta(minutes=2),
    )
    token = generate_encrypted_message({"user_id": str(user.pk), "id": str(row.pk)})
    return row, token


@pytest.mark.django_db
def test_decode_token_caches_sha256_digest_never_raw_token(user):
    row, token = _make_access_token(user)
    cache_key = f"access_token_{row.pk}"
    cache.delete(cache_key)

    authenticated, returned, _ = decode_token(token)
    assert authenticated.pk == user.pk
    assert returned == token

    cached = cache.get(cache_key)
    assert isinstance(cached, dict)
    assert cached["token_digest"] == access_token_cache_digest(token)
    assert "token" not in cached
    assert token not in repr(cached)
    _assert_old_pods_see_a_cache_miss(cached)

    # Warm hit authenticates cleanly using the stored digest.
    warm_user, warm_returned, _ = decode_token(token)
    assert warm_user.pk == user.pk
    assert warm_returned == token


@pytest.mark.django_db
def test_decode_token_evicts_and_rewrites_legacy_raw_token_cache_entry(user):
    row, token = _make_access_token(user)
    cache_key = f"access_token_{row.pk}"
    cache.set(
        cache_key,
        {"token": token, "user": user, "non_saml_v1": True},
        timeout=300,
    )

    authenticated, _, _ = decode_token(token)
    assert authenticated.pk == user.pk

    rewritten = cache.get(cache_key)
    assert isinstance(rewritten, dict)
    assert rewritten["token_digest"] == access_token_cache_digest(token)
    assert "token" not in rewritten
    assert token not in repr(rewritten)


@pytest.mark.django_db
def test_decode_token_rejects_mismatched_digest_and_revalidates(user):
    row, token = _make_access_token(user)
    cache_key = f"access_token_{row.pk}"
    cache.set(
        cache_key,
        {
            "token_digest": access_token_cache_digest("different-bearer-token"),
            "user": user,
            "non_saml_v1": True,
        },
        timeout=300,
    )

    with patch("accounts.authentication.cache.delete", wraps=cache.delete) as spy_del:
        authenticated, _, _ = decode_token(token)

    assert authenticated.pk == user.pk
    spy_del.assert_called_with(cache_key)
    refreshed = cache.get(cache_key)
    assert refreshed["token_digest"] == access_token_cache_digest(token)
    assert "token" not in refreshed


@pytest.mark.django_db(transaction=True)
def test_issue_tokens_writes_digest_only_entries(user):
    pair = issue_tokens(user)
    access_id = decrypt_message(pair["access"])["id"]
    refresh_id = decrypt_message(pair["refresh"])["id"]

    access_entry = cache.get(f"access_token_{access_id}")
    refresh_entry = cache.get(f"refresh_token_{refresh_id}")

    assert isinstance(access_entry, dict)
    assert access_entry["token_digest"] == access_token_cache_digest(pair["access"])
    assert "token" not in access_entry
    assert pair["access"] not in repr(access_entry)
    _assert_old_pods_see_a_cache_miss(access_entry)

    assert isinstance(refresh_entry, dict)
    assert refresh_entry["token_digest"] == access_token_cache_digest(pair["refresh"])
    assert "token" not in refresh_entry
    assert pair["refresh"] not in repr(refresh_entry)


@pytest.mark.django_db
def test_token_refresh_view_caches_digest_only_entry(api_client, user):
    refresh_row = AuthToken.objects.create(
        user=user,
        auth_type=AuthTokenType.REFRESH.value,
        is_active=True,
        last_used_at=timezone.now(),
    )
    refresh_token = generate_encrypted_message(
        {"user_id": str(user.pk), "id": str(refresh_row.pk)}
    )

    response = api_client.post(
        "/accounts/token/refresh/",
        {"refresh": refresh_token},
        format="json",
    )
    assert response.status_code == status.HTTP_200_OK, response.content
    body = response.json()
    new_access = body.get("access") or body.get("result", {}).get("access")
    assert new_access
    access_id = decrypt_message(new_access)["id"]

    cached = cache.get(f"access_token_{access_id}")
    assert isinstance(cached, dict)
    assert cached["token_digest"] == access_token_cache_digest(new_access)
    assert "token" not in cached
    assert new_access not in repr(cached)
    _assert_old_pods_see_a_cache_miss(cached)


@pytest.mark.django_db
def test_oauth_access_token_issuer_caches_digest_only_entry(user):
    token = _issue_oauth_access_token(user, auth_origin=OAUTH_GOOGLE_ORIGIN)
    access_id = decrypt_message(token)["id"]

    cached = cache.get(f"access_token_{access_id}")
    assert isinstance(cached, dict)
    assert cached["token_digest"] == access_token_cache_digest(token)
    assert "token" not in cached
    assert token not in repr(cached)
    _assert_old_pods_see_a_cache_miss(cached)
