"""Tests for MCP OAuth utilities and models."""

import hashlib
import time
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest
from django.conf import global_settings
from django.contrib.auth.hashers import check_password, get_hasher
from django.core.cache import cache

from mcp_server.oauth_utils import (
    decrypt_oauth_token,
    generate_authorization_code,
    generate_oauth_token,
    generate_refresh_token,
    hash_client_secret,
    verify_client_secret,
)
from mcp_server.views.oauth import LEGACY_CODE_SESSION_PREFIX


class TestGenerateAuthorizationCode:
    def test_returns_string(self):
        code = generate_authorization_code()
        assert isinstance(code, str)
        assert len(code) > 20

    def test_unique_codes(self):
        codes = {generate_authorization_code() for _ in range(50)}
        assert len(codes) == 50


class TestOAuthTokenRoundTrip:
    def test_access_token_round_trip(self):
        token, expires_at = generate_oauth_token(
            user_id="user-123",
            org_id="org-456",
            workspace_id="ws-789",
            client_id="client-abc",
            scope=["evaluations", "datasets"],
        )
        assert isinstance(token, str)
        assert isinstance(expires_at, datetime)

        payload = decrypt_oauth_token(token)
        assert payload is not None
        assert payload["type"] == "mcp_oauth"
        assert payload["user_id"] == "user-123"
        assert payload["org_id"] == "org-456"
        assert payload["workspace_id"] == "ws-789"
        assert payload["client_id"] == "client-abc"
        assert payload["scope"] == ["evaluations", "datasets"]

    def test_access_token_with_null_workspace(self):
        token, _ = generate_oauth_token(
            user_id="u1",
            org_id="o1",
            workspace_id=None,
            client_id="c1",
            scope=[],
        )
        payload = decrypt_oauth_token(token)
        assert payload is not None
        assert payload["workspace_id"] is None

    def test_refresh_token_round_trip(self):
        token = generate_refresh_token(
            user_id="user-123",
            org_id="org-456",
            client_id="client-abc",
            scope=["datasets"],
        )
        assert isinstance(token, str)

        payload = decrypt_oauth_token(token)
        assert payload is not None
        assert payload["type"] == "mcp_refresh_scoped"
        assert payload["user_id"] == "user-123"
        assert payload["org_id"] == "org-456"
        assert payload["client_id"] == "client-abc"
        assert payload["scope"] == ["datasets"]


class TestExpiredToken:
    def test_expired_access_token_returns_none(self):
        # Generate a token that expired 1 second ago
        with patch("mcp_server.oauth_utils.datetime") as mock_dt:
            mock_dt.now.return_value = datetime(2020, 1, 1, tzinfo=UTC)
            mock_dt.side_effect = lambda *a, **kw: datetime(*a, **kw)
            token, _ = generate_oauth_token(
                user_id="u1",
                org_id="o1",
                workspace_id=None,
                client_id="c1",
                scope=[],
                expires_in=1,
            )

        # Token was created with expires_at = 2020-01-01 00:00:01 UTC
        # Current time is now >> that, so it should be expired
        payload = decrypt_oauth_token(token)
        assert payload is None

    def test_refresh_token_expires_after_ttl(self):
        with patch("mcp_server.oauth_utils.datetime") as mock_dt:
            mock_dt.now.return_value = datetime(2020, 1, 1, tzinfo=UTC)
            mock_dt.side_effect = lambda *a, **kw: datetime(*a, **kw)
            expired_token = generate_refresh_token(
                user_id="u1",
                org_id="o1",
                client_id="c1",
                scope=[],
            )

        assert decrypt_oauth_token(expired_token) is None

        fresh_token = generate_refresh_token(
            user_id="u1",
            org_id="o1",
            client_id="c1",
            scope=[],
        )
        payload = decrypt_oauth_token(fresh_token)
        assert payload is not None
        assert payload["type"] == "mcp_refresh_scoped"
        assert "expires_at" in payload


class TestInvalidToken:
    def test_garbage_string_returns_none(self):
        assert decrypt_oauth_token("not-a-real-token") is None

    def test_empty_string_returns_none(self):
        assert decrypt_oauth_token("") is None


class TestClientSecretHashing:
    def test_hash_and_verify(self):
        secret = "my-super-secret-value"
        hashed = hash_client_secret(secret)
        assert isinstance(hashed, str)
        assert hashed != secret
        assert verify_client_secret(secret, hashed)

    def test_wrong_secret_fails(self):
        hashed = hash_client_secret("correct-secret")
        assert not verify_client_secret("wrong-secret", hashed)

    def test_hash_is_salted(self):
        # Same secret twice must produce different hashes (per-hash salt) and
        # each stored hash must still verify against the original secret.
        h1 = hash_client_secret("same")
        h2 = hash_client_secret("same")
        assert h1 != h2
        assert verify_client_secret("same", h1)
        assert verify_client_secret("same", h2)

    def test_hash_uses_versioned_hasher_format(self):
        # Django hasher format (<algorithm>$[params]$<salt>$<digest>) rather
        # than a bare digest, so the algorithm can evolve without a migration.
        hashed = hash_client_secret("same")
        assert hashed.split("$", 1)[0]  # names the algorithm, e.g. md5/argon2id
        assert "$" in hashed

    def test_legacy_unsalted_hash_still_verifies(self):
        # Rows provisioned before salting was introduced store a bare SHA-256
        # hex digest; those must keep verifying (now via a constant-time
        # compare) so existing clients are not locked out.
        legacy = hashlib.sha256(b"legacy-secret").hexdigest()
        assert verify_client_secret("legacy-secret", legacy)
        assert not verify_client_secret("other-secret", legacy)

    def test_verify_rejects_malformed_stored_hash(self):
        assert not verify_client_secret("same", "")
        assert not verify_client_secret("same", "not-a-valid-hash")

    def test_verify_rejects_non_ascii_stored_hash_of_legacy_length(self):
        # A 64-character value that is not a hex digest must be rejected, not
        # raise: hmac.compare_digest() refuses non-ASCII str, which would turn
        # the token endpoint's bad-client answer (401) into a 500.
        assert not verify_client_secret("same", "\u00e9" * 64)

    @pytest.mark.parametrize("secret", [12345, ["a"], {"a": 1}, None, b"x"])
    def test_verify_rejects_non_string_secret_for_legacy_hash(self, secret):
        legacy = hashlib.sha256(b"legacy-secret").hexdigest()
        assert verify_client_secret(secret, legacy) is False

    @pytest.mark.parametrize("secret", [12345, ["a"], {"a": 1}, None, b"x"])
    def test_verify_rejects_non_string_secret_for_salted_hash(self, secret):
        # Stubbed because the real check_password() returns False for a None
        # secret by itself; the stub shows the secret never reaches it.
        stored = hash_client_secret("same")
        with patch("mcp_server.oauth_utils.check_password") as check:
            result = verify_client_secret(secret, stored)
        assert result is False
        check.assert_not_called()

    # In the malformed-hash tests below, each stored value names a loaded
    # hasher but has too few "$" fields (or a non-integer field) for that
    # hasher's decode(), so check_password() raises ValueError. A prefix
    # naming a hasher that is not loaded would prove nothing: check_password()
    # returns False for it without raising. Each test first asserts the bare
    # check_password() raises, so a case that stops reaching the try/except
    # fails here instead of passing quietly.
    @pytest.mark.parametrize("stored", ["md5$", "md5$x"])
    def test_verify_rejects_malformed_md5_stored_hash(self, settings, stored):
        settings.PASSWORD_HASHERS = ["django.contrib.auth.hashers.MD5PasswordHasher"]
        with pytest.raises(ValueError):
            check_password("same", stored)
        assert verify_client_secret("same", stored) is False

    @pytest.mark.parametrize(
        "stored",
        ["pbkdf2_sha256$", "pbkdf2_sha256$x", "pbkdf2_sha256$many$salt$hash"],
    )
    def test_verify_rejects_malformed_pbkdf2_stored_hash(self, settings, stored):
        # Django's default hasher list (the one production runs), so PBKDF2 is
        # both loaded and preferred.
        settings.PASSWORD_HASHERS = global_settings.PASSWORD_HASHERS
        with pytest.raises(ValueError):
            check_password("same", stored)
        assert verify_client_secret("same", stored) is False

    def test_verify_rejects_malformed_stored_hash_for_default_hasher(self):
        # The first PASSWORD_HASHERS entry is always loaded, whatever the list
        # holds, so "<its algorithm>$" always reaches its decode().
        stored = f"{get_hasher().algorithm}$"
        with pytest.raises(ValueError):
            check_password("same", stored)
        assert verify_client_secret("same", stored) is False

    @pytest.mark.parametrize("stored", [None, b"md5$x"])
    def test_verify_rejects_non_string_stored_hash(self, stored):
        # check_password() raises TypeError for these before any hasher is
        # looked up: None reaches len() in identify_hasher(), and bytes fail
        # the str startswith() in is_password_usable().
        with pytest.raises(TypeError):
            check_password("same", stored)
        assert verify_client_secret("same", stored) is False

    def test_verify_returns_false_when_check_password_raises_index_error(self):
        # No stored value is known to make Django's check_password() raise
        # IndexError, so a stub pins that arm of the guard.
        stored = hash_client_secret("same")
        with patch(
            "mcp_server.oauth_utils.check_password", side_effect=IndexError
        ) as check:
            result = verify_client_secret("same", stored)
        assert result is False
        check.assert_called_once_with("same", stored)

    def test_verify_rejects_unencodable_secret_for_legacy_hash(self):
        # A lone surrogate is a str that cannot be encoded as UTF-8, so the
        # legacy compare's secret.encode() raises UnicodeEncodeError.
        legacy = hashlib.sha256(b"legacy-secret").hexdigest()
        with pytest.raises(UnicodeEncodeError):
            "\ud800".encode()
        assert verify_client_secret("\ud800", legacy) is False

    def test_verify_returns_false_when_check_password_raises_overflow_error(self):
        # A corrupt stored work factor beyond the C int range makes a hasher
        # raise OverflowError; a stub pins that arm of the guard.
        stored = hash_client_secret("same")
        with patch(
            "mcp_server.oauth_utils.check_password", side_effect=OverflowError
        ) as check:
            result = verify_client_secret("same", stored)
        assert result is False
        check.assert_called_once_with("same", stored)


@pytest.mark.django_db
class TestMCPOAuthCodeModel:
    def test_is_expired_false_for_fresh_code(self, user, workspace):
        from mcp_server.models.oauth_client import MCPOAuthClient
        from mcp_server.models.oauth_code import MCPOAuthCode
        from mcp_server.oauth_utils import hash_client_secret
        from tfc.middleware.workspace_context import set_workspace_context

        set_workspace_context(
            workspace=workspace, organization=user.organization, user=user
        )

        client = MCPOAuthClient.objects.create(
            client_id="test-client",
            client_secret_hash=hash_client_secret("secret"),
            name="Test Client",
            redirect_uris=["https://example.com/callback"],
        )
        code = MCPOAuthCode.objects.create(
            code="test-code-123",
            client=client,
            user=user,
            organization=user.organization,
            workspace=workspace,
            redirect_uri="https://example.com/callback",
            scope=["evaluations"],
        )
        cache.set(
            f"{LEGACY_CODE_SESSION_PREFIX}test-code-123",
            user.get_session_auth_hash(),
            600,
        )
        assert not code.is_expired
        assert not code.used

    def test_is_expired_true_after_ttl(self, user, workspace):
        from django.utils import timezone as dj_timezone

        from mcp_server.models.oauth_client import MCPOAuthClient
        from mcp_server.models.oauth_code import MCPOAuthCode
        from mcp_server.oauth_utils import hash_client_secret
        from tfc.middleware.workspace_context import set_workspace_context

        set_workspace_context(
            workspace=workspace, organization=user.organization, user=user
        )

        client = MCPOAuthClient.objects.create(
            client_id="test-client-2",
            client_secret_hash=hash_client_secret("secret"),
            name="Test Client 2",
            redirect_uris=["https://example.com/callback"],
        )
        code = MCPOAuthCode.objects.create(
            code="test-code-expired",
            client=client,
            user=user,
            organization=user.organization,
            workspace=workspace,
            redirect_uri="https://example.com/callback",
            scope=[],
        )
        cache.set(
            f"{LEGACY_CODE_SESSION_PREFIX}test-code-expired",
            user.get_session_auth_hash(),
            600,
        )
        # Manually set created_at to 11 minutes ago
        MCPOAuthCode.objects.filter(pk=code.pk).update(
            created_at=dj_timezone.now() - timedelta(minutes=11)
        )
        code.refresh_from_db()
        assert code.is_expired


@pytest.mark.django_db
class TestAuthorizationCodeConsumption:
    """Authorization codes are single-use bearer grants (see issue #1134)."""

    def _setup_code(self, user, workspace, *, client_id, code_value):
        from mcp_server.models.oauth_client import MCPOAuthClient
        from mcp_server.models.oauth_code import MCPOAuthCode
        from mcp_server.oauth_utils import hash_client_secret
        from tfc.middleware.workspace_context import set_workspace_context

        set_workspace_context(
            workspace=workspace, organization=user.organization, user=user
        )
        client = MCPOAuthClient.objects.create(
            client_id=client_id,
            client_secret_hash=hash_client_secret("test-secret"),
            name="Test Client",
            redirect_uris=["https://example.com/callback"],
        )
        MCPOAuthCode.objects.create(
            code=code_value,
            client=client,
            user=user,
            organization=user.organization,
            workspace=workspace,
            redirect_uri="https://example.com/callback",
            scope=["evaluations"],
        )
        cache.set(
            f"{LEGACY_CODE_SESSION_PREFIX}{code_value}",
            user.get_session_auth_hash(),
            600,
        )
        return client

    def _exchange(self, code_value, client_id):
        from rest_framework.test import APIClient

        return APIClient().post(
            "/mcp/oauth/token/",
            {
                "grant_type": "authorization_code",
                "code": code_value,
                "client_id": client_id,
                "client_secret": "test-secret",
                "redirect_uri": "https://example.com/callback",
            },
            format="json",
        )

    def test_valid_code_exchange_succeeds(self, user, workspace):
        """Regression guard: the happy path still mints tokens."""
        self._setup_code(user, workspace, client_id="cc-1", code_value="code-ok")

        response = self._exchange("code-ok", "cc-1")

        assert response.status_code == 200
        assert response.data["access_token"]
        assert response.data["refresh_token"]
        assert response.data["token_type"] == "Bearer"

    def test_reused_code_is_rejected(self, user, workspace):
        """Replaying a consumed code must fail with invalid_grant."""
        self._setup_code(user, workspace, client_id="cc-2", code_value="code-replay")

        first = self._exchange("code-replay", "cc-2")
        assert first.status_code == 200

        second = self._exchange("code-replay", "cc-2")
        assert second.status_code == 400
        assert second.data["error"] == "invalid_grant"

    def test_concurrent_claim_yields_single_winner(self, user, workspace):
        """Simulate two simultaneous exchanges: the atomic compare-and-swap
        lets exactly one flip used False->True. The second claim affects 0 rows,
        which is what drives the invalid_grant response in the view."""
        from mcp_server.models.oauth_code import MCPOAuthCode

        self._setup_code(user, workspace, client_id="cc-3", code_value="code-race")
        code = MCPOAuthCode.objects.get(code="code-race")

        first_claim = MCPOAuthCode.objects.filter(pk=code.pk, used=False).update(
            used=True
        )
        second_claim = MCPOAuthCode.objects.filter(pk=code.pk, used=False).update(
            used=True
        )

        assert first_claim == 1
        assert second_claim == 0


@pytest.mark.unit
class TestConsentRedirectBase:
    """The consent page lives on the UI that every other link names,
    settings.FRONTEND_BASE_URL (FRONTEND_URL, else APP_BASE_URL)."""

    def test_uses_the_frontend_base_url(self, monkeypatch, settings):
        from mcp_server.oauth_provider import FutureAGIOAuthProvider

        monkeypatch.delenv("FRONTEND_URL", raising=False)
        settings.APP_BASE_URL = "https://app.example.com"
        settings.FRONTEND_BASE_URL = "https://ui.example.com"

        assert FutureAGIOAuthProvider().frontend_url == "https://ui.example.com"

    def test_without_one_the_dev_ui(self, settings):
        from mcp_server.oauth_provider import FutureAGIOAuthProvider

        settings.FRONTEND_BASE_URL = ""

        assert FutureAGIOAuthProvider().frontend_url == "http://localhost:3031"

    @pytest.mark.parametrize(
        "frontend_base_url, consent_base",
        [
            ("https://app.example.com", "https://app.example.com"),
            ("https://ui.example.com", "https://ui.example.com"),
        ],
    )
    def test_the_oauth_app_gives_its_provider_the_consent_base(
        self, monkeypatch, settings, frontend_base_url, consent_base
    ):
        from mcp_server import mcp_app, oauth_provider

        monkeypatch.delenv("FRONTEND_URL", raising=False)
        settings.APP_BASE_URL = "https://app.example.com"
        settings.FRONTEND_BASE_URL = frontend_base_url
        monkeypatch.setattr(mcp_app, "_oauth_app", None)
        providers = []

        class RecordingProvider(oauth_provider.FutureAGIOAuthProvider):
            def __init__(self, frontend_url=None):
                super().__init__(frontend_url=frontend_url)
                providers.append(self)

        monkeypatch.setattr(oauth_provider, "FutureAGIOAuthProvider", RecordingProvider)

        app = mcp_app.get_mcp_oauth_app()

        [provider] = providers
        assert provider.frontend_url == consent_base
        paths = {route.path for route in app.routes}
        assert {"/authorize", "/token", "/register"} <= paths
        # Built once per process.
        assert mcp_app.get_mcp_oauth_app() is app and len(providers) == 1


def _code_exchange_fixture(user, workspace, *, client_id, code_value, secret):
    from mcp_server.models.oauth_client import MCPOAuthClient
    from mcp_server.models.oauth_code import MCPOAuthCode
    from mcp_server.oauth_utils import hash_client_secret
    from tfc.middleware.workspace_context import set_workspace_context

    set_workspace_context(
        workspace=workspace, organization=user.organization, user=user
    )
    client = MCPOAuthClient.objects.create(
        client_id=client_id,
        client_secret_hash=hash_client_secret(secret),
        name=f"Client {client_id}",
        redirect_uris=["https://example.com/callback"],
    )
    if code_value is None:
        return client, None
    code = MCPOAuthCode.objects.create(
        code=code_value,
        client=client,
        user=user,
        organization=user.organization,
        workspace=workspace,
        redirect_uri="https://example.com/callback",
        scope=["evaluations"],
    )
    cache.set(
        f"{LEGACY_CODE_SESSION_PREFIX}{code_value}", user.get_session_auth_hash(), 600
    )
    return client, code


def _post_code_exchange(code_value, client_id, secret, remote_addr="198.51.100.7"):
    from rest_framework.test import APIClient

    return APIClient().post(
        "/mcp/oauth/token/",
        {
            "grant_type": "authorization_code",
            "code": code_value,
            "client_id": client_id,
            "client_secret": secret,
            "redirect_uri": "https://example.com/callback",
        },
        format="json",
        REMOTE_ADDR=remote_addr,
    )


def _stored_access_tokens(user):
    from mcp_server.models.connection import MCPConnection

    return [
        c.oauth_token_encrypted
        for c in MCPConnection.no_workspace_objects.filter(user=user, deleted=False)
        if c.oauth_token_encrypted
    ]


@pytest.mark.django_db
class TestAuthorizationCodeExchangeRace:
    """The token view must mint tokens for an authorization code at most once,
    even when two exchanges both pass the ``used=False`` read."""

    @pytest.fixture(autouse=True)
    def _clear_cache(self):
        from django.core.cache import cache

        cache.clear()
        yield
        cache.clear()

    def test_exchange_that_loses_the_claim_mints_no_token(self, user, workspace):
        """Another exchange consumes the code after this one read it: this one
        must answer invalid_grant and mint nothing."""
        from mcp_server.models.oauth_code import MCPOAuthCode

        _code_exchange_fixture(
            user, workspace, client_id="race-1", code_value="race-code-1", secret="s1"
        )

        def concurrent_winner_consumes(code_obj):
            MCPOAuthCode.objects.filter(pk=code_obj.pk).update(used=True)
            return False

        with (
            patch.object(
                MCPOAuthCode,
                "is_expired",
                property(concurrent_winner_consumes),
            ),
            patch("mcp_server.views.oauth.generate_oauth_token") as mint_access,
            patch("mcp_server.views.oauth.generate_refresh_token") as mint_refresh,
        ):
            mint_access.return_value = (
                "synthetic-access",
                datetime.now(UTC) + timedelta(hours=1),
            )
            mint_refresh.return_value = "synthetic-refresh"
            response = _post_code_exchange("race-code-1", "race-1", "s1")

        assert response.status_code == 400
        assert response.data["error"] == "invalid_grant"
        assert "access_token" not in response.data
        mint_access.assert_not_called()
        mint_refresh.assert_not_called()
        assert _stored_access_tokens(user) == []

    def test_expired_code_is_refused(self, user, workspace):
        from datetime import timedelta as td

        from django.utils import timezone as dj_tz

        from mcp_server.models.oauth_code import MCPOAuthCode

        _, code = _code_exchange_fixture(
            user, workspace, client_id="exp-1", code_value="exp-code-1", secret="s1"
        )
        MCPOAuthCode.objects.filter(pk=code.pk).update(
            created_at=dj_tz.now() - td(minutes=11)
        )

        response = _post_code_exchange("exp-code-1", "exp-1", "s1")

        assert response.status_code == 400
        assert response.data["error"] == "invalid_grant"
        assert "access_token" not in response.data
        assert _stored_access_tokens(user) == []

    def test_code_of_another_client_is_refused(self, user, workspace):
        """A different registered client, with its own valid secret, cannot
        redeem a code issued to someone else, and the code stays usable for
        the client it was issued to."""
        _, code = _code_exchange_fixture(
            user, workspace, client_id="owner-1", code_value="own-code-1", secret="s1"
        )
        _code_exchange_fixture(
            user, workspace, client_id="intruder-1", code_value=None, secret="s2"
        )

        foreign = _post_code_exchange("own-code-1", "intruder-1", "s2")

        assert foreign.status_code == 400
        assert foreign.data["error"] == "invalid_grant"
        assert "access_token" not in foreign.data
        code.refresh_from_db()
        assert code.used is False

        owner = _post_code_exchange(
            "own-code-1", "owner-1", "s1", remote_addr="198.51.100.8"
        )
        assert owner.status_code == 200
        assert owner.data["access_token"]


@pytest.mark.django_db(transaction=True)
def test_concurrent_code_exchanges_on_postgres_yield_one_token(user, workspace):
    """Two real threads, each with its own PostgreSQL connection, both read the
    unused code before either claims it. Exactly one may receive tokens."""
    import threading
    from concurrent.futures import ThreadPoolExecutor

    from django.core.cache import cache
    from django.db import connection

    from mcp_server.models.oauth_code import MCPOAuthCode

    cache.clear()
    _code_exchange_fixture(
        user, workspace, client_id="pg-race", code_value="pg-race-code", secret="s1"
    )
    both_read = threading.Barrier(2)
    original_is_expired = MCPOAuthCode.is_expired

    def wait_for_both_reads(code_obj):
        both_read.wait(timeout=10)
        return original_is_expired.fget(code_obj)

    def exchange(index):
        try:
            return _post_code_exchange(
                "pg-race-code", "pg-race", "s1", remote_addr=f"198.51.100.{20 + index}"
            )
        finally:
            connection.close()

    try:
        with patch.object(MCPOAuthCode, "is_expired", property(wait_for_both_reads)):
            with ThreadPoolExecutor(max_workers=2) as pool:
                responses = list(pool.map(exchange, range(2)))
    finally:
        cache.clear()

    statuses = sorted(r.status_code for r in responses)
    assert statuses == [200, 400], [r.data for r in responses]
    loser = next(r for r in responses if r.status_code == 400)
    assert loser.data["error"] == "invalid_grant"
    assert "access_token" not in loser.data
    assert MCPOAuthCode.objects.get(code="pg-race-code").used is True


@pytest.mark.usefixtures("memory_grants")
class TestSDKTokenEndpointCodeReplay:
    @pytest.fixture(autouse=True)
    def _synthetic_principals_active(self, monkeypatch):
        from mcp_server import oauth_provider

        monkeypatch.setattr(oauth_provider, "_principal_is_active", lambda *args: True)
        monkeypatch.setattr(oauth_provider, "close_old_connections", lambda: None)

    """The MCP SDK ``/token`` route (FutureAGIOAuthProvider, cache-backed codes)
    must also redeem an authorization code at most once."""

    REDIRECT_URI = "https://client.example.com/callback"
    VERIFIER = "v" * 64

    @pytest.fixture(autouse=True)
    def _clear_cache(self, monkeypatch):
        from django.core.cache import cache

        from mcp_server import oauth_provider

        # These tests use synthetic UUIDs with no database to pin SDK code
        # replay and client-binding behaviour.
        monkeypatch.setattr(
            oauth_provider,
            "_grant_connection",
            lambda *args, **kwargs: ("connection-1", "gen-1", None),
        )
        monkeypatch.setattr(oauth_provider, "close_old_connections", lambda: None)
        cache.clear()
        yield
        cache.clear()

    def _challenge(self):
        import base64
        import hashlib

        digest = hashlib.sha256(self.VERIFIER.encode()).digest()
        return base64.urlsafe_b64encode(digest).decode().rstrip("=")

    def _seed_code(self, client_id, code_value):
        from django.core.cache import cache
        from pydantic import AnyUrl

        from mcp_server.oauth_provider import (
            CODE_PREFIX,
            CODE_TTL,
            FutureAGIAuthorizationCode,
        )

        code = FutureAGIAuthorizationCode(
            code=code_value,
            scopes=["evaluations"],
            expires_at=time.time() + CODE_TTL,
            client_id=client_id,
            code_challenge=self._challenge(),
            redirect_uri=AnyUrl(self.REDIRECT_URI),
            redirect_uri_provided_explicitly=True,
            user_id="00000000-0000-0000-0000-000000000001",
            organization_id="00000000-0000-0000-0000-000000000002",
            workspace_id=None,
        )
        cache.set(f"{CODE_PREFIX}{code_value}", code.model_dump(mode="json"), CODE_TTL)

    def _app(self, monkeypatch, provider_cls=None):
        from mcp_server import mcp_app, oauth_provider

        monkeypatch.setattr(mcp_app, "_oauth_app", None)
        if provider_cls is not None:
            monkeypatch.setattr(oauth_provider, "FutureAGIOAuthProvider", provider_cls)
        return mcp_app.get_mcp_oauth_app()

    async def _register(self, http):
        response = await http.post(
            "/register",
            json={
                "redirect_uris": [self.REDIRECT_URI],
                "token_endpoint_auth_method": "client_secret_post",
                "grant_types": ["authorization_code", "refresh_token"],
                "response_types": ["code"],
                "client_name": "Synthetic MCP client",
            },
        )
        assert response.status_code == 201, response.text
        return response.json()

    # b"" and b"not json" fail to parse, and the registration middleware answers.
    # b"[]" is valid JSON; the SDK's own metadata validation rejects it, so it
    # pins that both layers speak the same OAuth error.
    @pytest.mark.parametrize("body", [b"", b"not json", b"[]"])
    @pytest.mark.parametrize("prefix", ["", "/oauth"])
    async def test_invalid_registration_json_returns_oauth_error(
        self, monkeypatch, body, prefix
    ):
        import httpx
        from starlette.applications import Starlette
        from starlette.routing import Mount

        app = self._app(monkeypatch)
        if prefix:
            # A mounted app keeps the prefix in scope["path"].
            app = Starlette(routes=[Mount(prefix, app=app)])
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://testserver"
        ) as http:
            response = await http.post(
                f"{prefix}/register",
                content=body,
                headers={"content-type": "application/json"},
            )

        assert response.status_code == 400, response.text
        assert response.json()["error"] == "invalid_client_metadata"
        assert response.json()["error_description"]

    async def test_trailing_slash_registration_redirects_then_returns_oauth_error(
        self, monkeypatch
    ):
        # tfc.asgi.http_router forwards /register/ to this app unchanged. The
        # router answers with a 307 before any route runs, so the client sees
        # the redirect first and the OAuth error after following it.
        import httpx

        transport = httpx.ASGITransport(app=self._app(monkeypatch))
        async with httpx.AsyncClient(
            transport=transport, base_url="http://testserver"
        ) as http:
            redirect = await http.post(
                "/register/",
                content=b"not json",
                headers={"content-type": "application/json"},
            )
            followed = await http.post(
                "/register/",
                content=b"not json",
                headers={"content-type": "application/json"},
                follow_redirects=True,
            )

        assert redirect.status_code == 307
        assert redirect.headers["location"].endswith("/register")
        assert [r.status_code for r in followed.history] == [307]
        assert followed.status_code == 400, followed.text
        assert followed.json()["error"] == "invalid_client_metadata"

    def _token_form(self, client, code_value):
        return {
            "grant_type": "authorization_code",
            "code": code_value,
            "redirect_uri": self.REDIRECT_URI,
            "client_id": client["client_id"],
            "client_secret": client["client_secret"],
            "code_verifier": self.VERIFIER,
        }

    async def test_concurrent_exchanges_of_one_code_yield_one_token(self, monkeypatch):
        import asyncio

        import httpx

        from mcp_server import oauth_provider

        both_loaded = asyncio.Barrier(2)

        class BothLoadFirstProvider(oauth_provider.FutureAGIOAuthProvider):
            async def load_authorization_code(self, client, authorization_code):
                code = await super().load_authorization_code(client, authorization_code)
                await asyncio.wait_for(both_loaded.wait(), timeout=10)
                return code

        app = self._app(monkeypatch, BothLoadFirstProvider)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://testserver"
        ) as http:
            client = await self._register(http)
            self._seed_code(client["client_id"], "sdk-race-code")
            form = self._token_form(client, "sdk-race-code")
            responses = await asyncio.gather(
                http.post("/token", data=form), http.post("/token", data=form)
            )

        statuses = sorted(r.status_code for r in responses)
        assert statuses == [200, 400], [r.text for r in responses]
        loser = next(r for r in responses if r.status_code == 400)
        assert loser.json()["error"] == "invalid_grant"
        assert "access_token" not in loser.json()

    async def test_single_exchange_succeeds_and_replay_is_refused(self, monkeypatch):
        import httpx

        app = self._app(monkeypatch)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://testserver"
        ) as http:
            client = await self._register(http)
            self._seed_code(client["client_id"], "sdk-code-ok")
            form = self._token_form(client, "sdk-code-ok")

            first = await http.post("/token", data=form)
            second = await http.post("/token", data=form)

        assert first.status_code == 200, first.text
        assert first.json()["access_token"]
        assert first.json()["refresh_token"]
        assert second.status_code == 400
        assert second.json()["error"] == "invalid_grant"

    async def test_code_of_another_client_is_refused(self, monkeypatch):
        import httpx

        app = self._app(monkeypatch)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://testserver"
        ) as http:
            owner = await self._register(http)
            intruder = await self._register(http)
            self._seed_code(owner["client_id"], "sdk-owned-code")

            foreign = await http.post(
                "/token", data=self._token_form(intruder, "sdk-owned-code")
            )
            owner_exchange = await http.post(
                "/token", data=self._token_form(owner, "sdk-owned-code")
            )

        assert foreign.status_code == 400
        assert foreign.json()["error"] == "invalid_grant"
        assert owner_exchange.status_code == 200, owner_exchange.text


@pytest.mark.django_db
class TestOAuthCodeRedirectBindingAndCleanup:
    def test_code_exchange_requires_matching_redirect_uri(self, user, workspace):
        from django.core.cache import cache
        from rest_framework.test import APIClient

        cache.clear()
        _code_exchange_fixture(
            user,
            workspace,
            client_id="redir-1",
            code_value="redir-code-1",
            secret="redir-secret",
        )

        omitted = APIClient().post(
            "/mcp/oauth/token/",
            {
                "grant_type": "authorization_code",
                "code": "redir-code-1",
                "client_id": "redir-1",
                "client_secret": "redir-secret",
            },
            format="json",
            REMOTE_ADDR="198.51.100.8",
        )
        assert omitted.status_code == 400
        assert omitted.json()["error"] == "invalid_grant"

        empty = APIClient().post(
            "/mcp/oauth/token/",
            {
                "grant_type": "authorization_code",
                "code": "redir-code-1",
                "client_id": "redir-1",
                "client_secret": "redir-secret",
                "redirect_uri": "",
            },
            format="json",
            REMOTE_ADDR="198.51.100.8",
        )
        assert empty.status_code == 400
        assert empty.json()["error"] == "invalid_request"

        mismatched = APIClient().post(
            "/mcp/oauth/token/",
            {
                "grant_type": "authorization_code",
                "code": "redir-code-1",
                "client_id": "redir-1",
                "client_secret": "redir-secret",
                "redirect_uri": "https://other.example/callback",
            },
            format="json",
            REMOTE_ADDR="198.51.100.8",
        )
        assert mismatched.status_code == 400
        assert mismatched.json()["error"] == "invalid_grant"

        matched = _post_code_exchange(
            "redir-code-1", "redir-1", "redir-secret", remote_addr="198.51.100.8"
        )
        assert matched.status_code == 200
        assert matched.json()["access_token"]

    def test_provider_does_not_expose_auto_approve(self):
        from mcp_server.oauth_provider import FutureAGIOAuthProvider

        assert not hasattr(FutureAGIOAuthProvider, "_auto_approve")
