"""Tests for atomic OAuth registration renewal, rollback, and callback queries."""

import json
import time
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from django.core.cache import cache, caches
from django.test import override_settings
from mcp.server.auth.provider import RegistrationError, TokenError
from mcp.shared.auth import OAuthClientInformationFull
from pydantic import AnyUrl

from mcp_server import mcp_app, oauth_provider
from mcp_server.models.oauth_client import MCPOAuthClient
from mcp_server.models.oauth_code import MCPOAuthCode
from mcp_server.oauth_provider import (
    ACCESS_PREFIX,
    APPROVE_PREFIX,
    CLIENT_META_PREFIX,
    CLIENT_OWNER_PREFIX,
    CLIENT_PREFIX,
    CLIENT_TTL,
    CODE_PREFIX,
    REFRESH_PREFIX,
    REFRESH_TTL,
    USER_GRANTS_INDEX_PREFIX,
    FutureAGIAccessToken,
    FutureAGIAuthorizationCode,
    FutureAGIOAuthProvider,
    FutureAGIRefreshToken,
)
from mcp_server.oauth_utils import (
    generate_refresh_token,
    hash_client_secret,
    is_allowed_redirect_uri,
)
from mcp_server.provider_refresh_grants import GrantUnavailableError
from mcp_server.views.oauth import _consent_redirect

HTTPS_CALLBACK = "https://client.example.com/callback"
REDIS_CACHES = {
    "default": {
        "BACKEND": "django_redis.cache.RedisCache",
        # Never dialled: get_redis_connection is mocked and make_key is local.
        "LOCATION": "redis://127.0.0.1:1/0",
        "KEY_PREFIX": "futureagi",
        "OPTIONS": {"CLIENT_CLASS": "django_redis.client.DefaultClient"},
    }
}


@pytest.fixture(autouse=True)
def _keep_test_connection(monkeypatch):
    # Prevent refresh principal checks from closing the test transaction's DB conn.
    monkeypatch.setattr(oauth_provider, "close_old_connections", lambda: None)


class _OneShotFailingCache:
    """Delegate to ``caches["default"]`` while injecting a single failure."""

    def __init__(self, *, fail_method: str, key_prefix: str):
        self._fail_method = fail_method
        self._key_prefix = key_prefix
        self.failures = 0

    def _maybe_fail(self, method: str, key: str) -> None:
        if (
            self.failures == 0
            and method == self._fail_method
            and key.startswith(self._key_prefix)
        ):
            self.failures += 1
            raise RuntimeError(f"injected {method} failure for {self._key_prefix}")

    def touch(self, key, *args, **kwargs):
        self._maybe_fail("touch", key)
        return caches["default"].touch(key, *args, **kwargs)

    def set(self, key, value, *args, **kwargs):
        self._maybe_fail("set", key)
        return caches["default"].set(key, value, *args, **kwargs)

    def add(self, key, value, *args, **kwargs):
        self._maybe_fail("add", key)
        return caches["default"].add(key, value, *args, **kwargs)

    def delete(self, key, *args, **kwargs):
        self._maybe_fail("delete", key)
        return caches["default"].delete(key, *args, **kwargs)

    def __getattr__(self, name: str):
        return getattr(caches["default"], name)


def _oauth_asgi_app(monkeypatch):
    monkeypatch.setattr(mcp_app, "_oauth_app", None)
    return mcp_app.get_mcp_oauth_app()


async def _register_dynamic_client(http: httpx.AsyncClient, redirect_uri: str):
    return await http.post(
        "/register",
        json={
            "redirect_uris": [redirect_uri],
            "token_endpoint_auth_method": "client_secret_post",
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
            "client_name": "Renewal Test Client",
        },
        headers={"x-forwarded-for": "203.0.113.42"},
    )


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    ("fail_method", "key_prefix"),
    [
        ("touch", CLIENT_PREFIX),
        ("touch", CLIENT_OWNER_PREFIX),
        ("set", REFRESH_PREFIX),
        ("set", ACCESS_PREFIX),
    ],
    ids=["touch-client", "touch-owner", "set-refresh", "set-access"],
)
async def test_one_shot_renewal_failure_keeps_refresh_token_usable(
    monkeypatch, user, workspace, fail_method, key_prefix
):
    """A cache error during refresh rotation/renewal leaves the refresh token usable."""
    provider = FutureAGIOAuthProvider()
    transport = httpx.ASGITransport(
        app=_oauth_asgi_app(monkeypatch), raise_app_exceptions=False
    )
    async with httpx.AsyncClient(
        transport=transport, base_url="http://testserver"
    ) as http:
        registered = await _register_dynamic_client(http, HTTPS_CALLBACK)
        assert registered.status_code == 201
        creds = registered.json()
        client_id = creds["client_id"]
        client = await provider.get_client(client_id)
        assert client is not None

        code = FutureAGIAuthorizationCode(
            code="initial-code",
            client_id=client_id,
            scopes=["evaluations"],
            expires_at=time.time() + 600,
            code_challenge="challenge-value",
            redirect_uri=AnyUrl(HTTPS_CALLBACK),
            redirect_uri_provided_explicitly=True,
            user_id=str(user.id),
            organization_id=str(workspace.organization_id),
            workspace_id=str(workspace.id),
            session_hash=user.get_session_auth_hash(),
        )
        cache.set(f"{CODE_PREFIX}{code.code}", code.model_dump(mode="json"), 600)
        initial = await provider.exchange_authorization_code(client, code)
        refresh_token = initial.refresh_token
        assert refresh_token is not None

        faulty = _OneShotFailingCache(fail_method=fail_method, key_prefix=key_prefix)
        monkeypatch.setattr(oauth_provider, "cache", faulty)

        failed = await http.post(
            "/token",
            data={
                "grant_type": "refresh_token",
                "client_id": client_id,
                "client_secret": creds["client_secret"],
                "refresh_token": refresh_token,
            },
        )
        assert failed.status_code >= 500
        assert faulty.failures == 1
        assert cache.get(f"{REFRESH_PREFIX}{refresh_token}") is not None

        # Immediate retry with the same refresh token succeeds once the error clears.
        recovered = await http.post(
            "/token",
            data={
                "grant_type": "refresh_token",
                "client_id": client_id,
                "client_secret": creds["client_secret"],
                "refresh_token": refresh_token,
            },
        )
        assert recovered.status_code == 200, recovered.text
        body = recovered.json()
        assert body["refresh_token"] and body["refresh_token"] != refresh_token
        assert cache.get(f"{REFRESH_PREFIX}{refresh_token}") is None
        assert cache.get(f"{CLIENT_OWNER_PREFIX}{client_id}") == {
            "owner_user_id": str(user.id),
            "owner_organization_id": str(workspace.organization_id),
        }


@pytest.mark.usefixtures("memory_grants")
@pytest.mark.parametrize(
    ("fail_method", "key_prefix"),
    [
        ("touch", CLIENT_PREFIX),
        ("set", ACCESS_PREFIX),
    ],
    ids=["touch-client", "set-access"],
)
async def test_one_shot_renewal_failure_keeps_authorization_code_usable(
    monkeypatch, fail_method, key_prefix
):
    """A cache error during code-exchange renewal/publish leaves the code retryable."""
    monkeypatch.setattr(
        oauth_provider,
        "_grant_connection_on_fresh_connection",
        lambda *a, **kw: (None, None, None),
    )
    provider = FutureAGIOAuthProvider(frontend_url="https://app.example.com")
    client_info = OAuthClientInformationFull(
        client_id="client-code-retry",
        redirect_uris=[AnyUrl(HTTPS_CALLBACK)],
    )
    await provider.register_client(client_info)

    code = FutureAGIAuthorizationCode(
        code="retryable-auth-code",
        client_id=client_info.client_id,
        scopes=["evaluations"],
        expires_at=time.time() + 600,
        code_challenge="challenge-value",
        redirect_uri=AnyUrl(HTTPS_CALLBACK),
        redirect_uri_provided_explicitly=True,
        user_id="user-1",
        organization_id="org-1",
        workspace_id="ws-1",
    )
    code_key = f"{CODE_PREFIX}{code.code}"
    cache.set(code_key, code.model_dump(mode="json"), 600)

    faulty = _OneShotFailingCache(fail_method=fail_method, key_prefix=key_prefix)
    monkeypatch.setattr(oauth_provider, "cache", faulty)

    with pytest.raises(RuntimeError, match="injected"):
        await provider.exchange_authorization_code(client_info, code)

    assert faulty.failures == 1
    assert cache.get(code_key) is not None

    issued = await provider.exchange_authorization_code(client_info, code)
    assert issued.access_token and issued.refresh_token
    assert cache.get(code_key) is None


@pytest.mark.usefixtures("memory_grants")
async def test_atomic_renewal_at_expiry_boundary_preserves_attribution(monkeypatch):
    """If the clock crosses expiry mid-renewal, credentials and owner renew together."""
    monkeypatch.setattr(
        oauth_provider,
        "_grant_connection_on_fresh_connection",
        lambda *a, **kw: (None, None, None),
    )
    monkeypatch.setattr(
        oauth_provider,
        "_principal_is_active_on_fresh_connection",
        lambda *args, **kwargs: True,
    )
    monkeypatch.setattr(
        "mcp_server.oauth_provider._principal_is_active", lambda *args: True
    )

    t0 = time.time()
    expiry = t0 + CLIENT_TTL
    clock_state = {"now": t0, "ticks": []}

    def clock_now() -> float:
        if clock_state["ticks"]:
            clock_state["now"] = clock_state["ticks"].pop(0)
        return clock_state["now"]

    fake_clock = SimpleNamespace(time=clock_now)
    monkeypatch.setattr("django.core.cache.backends.base.time", fake_clock)
    monkeypatch.setattr("django.core.cache.backends.locmem.time", fake_clock)

    provider = FutureAGIOAuthProvider(frontend_url="https://app.example.com")
    client_info = OAuthClientInformationFull(
        client_id="client-boundary",
        redirect_uris=[AnyUrl(HTTPS_CALLBACK)],
    )
    await provider.register_client(client_info)

    code = FutureAGIAuthorizationCode(
        code="boundary-code",
        client_id=client_info.client_id,
        scopes=["evaluations"],
        expires_at=time.time() + 600,
        code_challenge="challenge-value",
        redirect_uri=AnyUrl(HTTPS_CALLBACK),
        redirect_uri_provided_explicitly=True,
        user_id="first-user",
        organization_id="first-org",
        workspace_id="ws-1",
    )
    cache.set(f"{CODE_PREFIX}{code.code}", code.model_dump(mode="json"), 600)
    issued = await provider.exchange_authorization_code(client_info, code)
    refresh = await provider.load_refresh_token(client_info, issued.refresh_token)
    assert refresh is not None

    # Arm the boundary ticks right as _commit_token_exchange starts so pre-commit
    # revocation cache lookups do not consume the mid-renewal ticks.
    orig_commit = oauth_provider._commit_token_exchange

    def _armed_commit(*args, **kwargs):
        clock_state["ticks"] = [expiry - 0.5, expiry + 5.0]
        return orig_commit(*args, **kwargs)

    monkeypatch.setattr(oauth_provider, "_commit_token_exchange", _armed_commit)
    rotated = await provider.exchange_refresh_token(client_info, refresh, [])
    assert rotated.refresh_token

    # Past original expiry, client, owner, and metadata all remain alive together.
    clock_state["now"] = expiry + 60.0
    assert await provider.get_client(client_info.client_id) is not None
    assert cache.get(f"{CLIENT_OWNER_PREFIX}{client_info.client_id}") == {
        "owner_user_id": "first-user",
        "owner_organization_id": "first-org",
    }
    meta = cache.get(f"{CLIENT_META_PREFIX}{client_info.client_id}")
    assert meta is not None
    assert meta["owner_user_id"] == "first-user"
    assert meta["owner_organization_id"] == "first-org"


@pytest.mark.usefixtures("memory_grants")
async def test_legacy_record_renewal_preserves_first_account_attribution(monkeypatch):
    """Legacy clients without an owner key preserve metadata owner on refresh."""
    monkeypatch.setattr(
        oauth_provider,
        "_grant_connection_on_fresh_connection",
        lambda *a, **kw: (None, None, None),
    )
    monkeypatch.setattr(
        oauth_provider,
        "_principal_is_active_on_fresh_connection",
        lambda *args, **kwargs: True,
    )
    monkeypatch.setattr(
        "mcp_server.oauth_provider._principal_is_active", lambda *args: True
    )

    provider = FutureAGIOAuthProvider(frontend_url="https://app.example.com")
    client_info = OAuthClientInformationFull(
        client_id="client-legacy-meta",
        redirect_uris=[AnyUrl(HTTPS_CALLBACK)],
    )
    await provider.register_client(client_info)

    # Simulate legacy record: owner recorded only in metadata, no separate owner key.
    cache.set(
        f"{CLIENT_META_PREFIX}{client_info.client_id}",
        {
            "registered_at": int(time.time()),
            "source": "legacy-source",
            "owner_user_id": "original-user",
            "owner_organization_id": "original-org",
        },
        CLIENT_TTL,
    )
    cache.delete(f"{CLIENT_OWNER_PREFIX}{client_info.client_id}")

    refresh = FutureAGIRefreshToken(
        token="legacy-refresh-token",
        client_id=client_info.client_id,
        scopes=["evaluations"],
        user_id="second-user",
        organization_id="second-org",
    )
    cache.set(f"{REFRESH_PREFIX}{refresh.token}", refresh.model_dump(mode="json"), 600)

    rotated = await provider.exchange_refresh_token(client_info, refresh, [])
    assert rotated.refresh_token

    expected_owner = {
        "owner_user_id": "original-user",
        "owner_organization_id": "original-org",
    }
    assert cache.get(f"{CLIENT_OWNER_PREFIX}{client_info.client_id}") == expected_owner
    meta = cache.get(f"{CLIENT_META_PREFIX}{client_info.client_id}")
    assert meta["owner_user_id"] == "original-user"
    assert meta["owner_organization_id"] == "original-org"
    assert meta["source"] == "legacy-source"


@pytest.mark.usefixtures("memory_grants")
async def test_renewal_restores_missing_meta_from_surviving_owner(monkeypatch):
    """If metadata is absent while owner survives, renewal restores metadata."""
    monkeypatch.setattr(
        oauth_provider,
        "_grant_connection_on_fresh_connection",
        lambda *a, **kw: (None, None, None),
    )
    monkeypatch.setattr(
        oauth_provider,
        "_principal_is_active_on_fresh_connection",
        lambda *args, **kwargs: True,
    )
    monkeypatch.setattr(
        "mcp_server.oauth_provider._principal_is_active", lambda *args: True
    )

    provider = FutureAGIOAuthProvider(frontend_url="https://app.example.com")
    client_info = OAuthClientInformationFull(
        client_id="client-owner-only",
        redirect_uris=[AnyUrl(HTTPS_CALLBACK)],
    )
    await provider.register_client(client_info)

    expected_owner = {
        "owner_user_id": "original-user",
        "owner_organization_id": "original-org",
    }
    cache.set(
        f"{CLIENT_OWNER_PREFIX}{client_info.client_id}", expected_owner, CLIENT_TTL
    )
    cache.delete(f"{CLIENT_META_PREFIX}{client_info.client_id}")

    refresh = FutureAGIRefreshToken(
        token="owner-only-refresh",
        client_id=client_info.client_id,
        scopes=["evaluations"],
        user_id="second-user",
        organization_id="second-org",
    )
    cache.set(f"{REFRESH_PREFIX}{refresh.token}", refresh.model_dump(mode="json"), 600)

    rotated = await provider.exchange_refresh_token(client_info, refresh, [])
    assert rotated.refresh_token
    assert cache.get(f"{CLIENT_OWNER_PREFIX}{client_info.client_id}") == expected_owner
    assert cache.get(f"{CLIENT_META_PREFIX}{client_info.client_id}") == expected_owner


async def test_expired_client_during_refresh_leaves_refresh_key_until_checked(
    monkeypatch,
):
    """Refresh against an expired client raises invalid_grant without restoring it."""
    monkeypatch.setattr(
        "mcp_server.oauth_provider._principal_is_active", lambda *args: True
    )

    provider = FutureAGIOAuthProvider(frontend_url="https://app.example.com")
    client_info = OAuthClientInformationFull(
        client_id="client-expired-check",
        redirect_uris=[AnyUrl(HTTPS_CALLBACK)],
    )
    refresh = FutureAGIRefreshToken(
        token="refresh-expired-client",
        client_id=client_info.client_id,
        scopes=["evaluations"],
        user_id="user-1",
        organization_id="org-1",
    )
    refresh_key = f"{REFRESH_PREFIX}{refresh.token}"
    cache.set(refresh_key, refresh.model_dump(mode="json"), 600)

    with pytest.raises(TokenError) as refused:
        await provider.exchange_refresh_token(client_info, refresh, [])

    assert refused.value.error == "invalid_grant"
    assert cache.get(refresh_key) is not None
    assert await provider.get_client(client_info.client_id) is None


@pytest.mark.parametrize(
    "uri",
    [
        f"{HTTPS_CALLBACK}?state=preset",
        f"{HTTPS_CALLBACK}?code=preset",
        f"{HTTPS_CALLBACK}?error=preset",
        f"{HTTPS_CALLBACK}?error_description=preset",
        f"{HTTPS_CALLBACK}?error_uri=https://evil.example.com",
        f"{HTTPS_CALLBACK}?view=editor&STATE=upper",
        f"{HTTPS_CALLBACK}?state=",
        f"{HTTPS_CALLBACK}?code",
        "http://localhost:3000/callback?error=denied",
        "cursor://callback?state=1",
    ],
)
def test_reserved_callback_query_names_rejected_by_validator(uri):
    assert is_allowed_redirect_uri(uri) is False


@pytest.mark.parametrize(
    "uri",
    [
        f"{HTTPS_CALLBACK}?view=editor",
        f"{HTTPS_CALLBACK}?state_id=123&code_hint=abc&error_page=1",
        "http://127.0.0.1:8080/callback?tab=traces",
    ],
)
def test_non_reserved_callback_query_names_still_allowed(uri):
    assert is_allowed_redirect_uri(uri) is True


@pytest.mark.parametrize("param", ["state", "code", "error"])
async def test_dynamic_registration_rejects_reserved_callback_query_param(
    monkeypatch, param
):
    provider = FutureAGIOAuthProvider(frontend_url="https://app.example.com")
    bad_uri = f"{HTTPS_CALLBACK}?{param}=preseeded"
    client_info = OAuthClientInformationFull(
        client_id=f"bad-query-{param}",
        redirect_uris=[AnyUrl(bad_uri)],
    )
    with pytest.raises(RegistrationError) as refused:
        await provider.register_client(client_info)
    assert refused.value.error == "invalid_redirect_uri"

    transport = httpx.ASGITransport(app=_oauth_asgi_app(monkeypatch))
    async with httpx.AsyncClient(
        transport=transport, base_url="http://testserver"
    ) as http:
        resp = await _register_dynamic_client(http, bad_uri)
    assert resp.status_code == 400
    assert resp.json()["error"] == "invalid_redirect_uri"


@pytest.mark.django_db
@pytest.mark.parametrize("param", ["state", "code", "error"])
@pytest.mark.parametrize("approved", [True, False], ids=["approve", "deny"])
def test_legacy_authorize_and_consent_reject_reserved_query_params(
    signed_in_client, param, approved
):
    """Legacy DB clients carrying reserved query names fail on approve and deny."""
    bad_uri = f"{HTTPS_CALLBACK}?view=editor&{param}=injected"
    MCPOAuthClient.objects.create(
        client_id=f"legacy-reserved-{param}-{approved}",
        client_secret_hash=hash_client_secret("secret-value"),
        name="Legacy Reserved Query Client",
        redirect_uris=[bad_uri],
        is_active=True,
    )

    authz = signed_in_client.get(
        "/mcp/oauth/authorize/",
        {
            "client_id": f"legacy-reserved-{param}-{approved}",
            "redirect_uri": bad_uri,
            "response_type": "code",
            "state": "caller-state",
        },
    )
    assert authz.status_code == 400
    assert authz.json() == {"status": False, "error": "Invalid redirect_uri"}

    consent = signed_in_client.post(
        "/mcp/oauth/consent/",
        {
            "client_id": f"legacy-reserved-{param}-{approved}",
            "redirect_uri": bad_uri,
            "state": "caller-state",
            "approved": approved,
            "selected_groups": ["context"],
        },
        format="json",
    )
    assert consent.status_code == 400
    assert consent.json() == {"status": False, "error": "Invalid redirect_uri"}
    assert not MCPOAuthCode.objects.filter(
        client__client_id=f"legacy-reserved-{param}-{approved}"
    ).exists()


@pytest.mark.django_db
@pytest.mark.parametrize("param", ["state", "code", "error"])
@pytest.mark.parametrize("approved", [True, False], ids=["approve", "deny"])
def test_sdk_approve_endpoints_reject_reserved_query_params(
    signed_in_client, param, approved
):
    """SDK approval endpoints reject reserved callback query params on approve/deny."""
    bad_uri = f"{HTTPS_CALLBACK}?{param}=injected"
    request_id = f"reserved-{param}-{approved}"
    cache.set(
        f"{APPROVE_PREFIX}{request_id}",
        {
            "client_id": "sdk-client",
            "client_name": "SDK Client",
            "redirect_uri": bad_uri,
            "redirect_uri_provided_explicitly": True,
            "code_challenge": "challenge-value",
            "scopes": ["context"],
            "state": "caller-state",
            "resource": None,
        },
        300,
    )

    info = signed_in_client.get("/mcp/oauth/approve-info/", {"request_id": request_id})
    assert info.status_code == 400

    decision = signed_in_client.post(
        "/mcp/oauth/approve/",
        {
            "request_id": request_id,
            "approved": approved,
            "selected_groups": ["context"],
        },
        format="json",
    )
    assert decision.status_code == 400


def test_consent_redirect_emits_single_value_per_oauth_parameter():
    resp = _consent_redirect(
        f"{HTTPS_CALLBACK}?view=editor&",
        code="issued-code",
        state="caller-state",
    )
    parsed = urlsplit(resp.data["result"]["redirect_url"])
    params = parse_qs(parsed.query)
    assert params == {
        "view": ["editor"],
        "code": ["issued-code"],
        "state": ["caller-state"],
    }


@pytest.mark.parametrize(
    ("script_outcome", "expected_error"),
    [
        (b"ok", None),
        (b"client_expired", "invalid_grant"),
        (b"grant_missing", "invalid_grant"),
        (b"grant_revoked", "invalid_grant"),
    ],
    ids=["ok", "client-expired", "grant-missing", "grant-revoked"],
)
def test_redis_backend_commits_token_exchange_via_single_lua_script(
    script_outcome, expected_error
):
    """On django-redis, commit runs grant check, renewal, and publish in one script."""
    script_mock = MagicMock(return_value=script_outcome)
    redis_conn = MagicMock()
    redis_conn.register_script.return_value = script_mock
    redis_conn.get.return_value = None

    access = FutureAGIAccessToken(
        token="new-access",
        client_id="redis-client",
        scopes=["evaluations"],
        expires_at=int(time.time()) + 3600,
        user_id="user-1",
        organization_id="org-1",
    )
    refresh = FutureAGIRefreshToken(
        token="new-refresh",
        client_id="redis-client",
        scopes=["evaluations"],
        user_id="user-1",
        organization_id="org-1",
    )

    with (
        override_settings(CACHES=REDIS_CACHES),
        patch("django_redis.get_redis_connection", return_value=redis_conn),
    ):
        if expected_error is None:
            oauth_provider._commit_token_exchange(
                grant_key=f"{REFRESH_PREFIX}old-refresh",
                grant_kind="refresh",
                grant_token="old-refresh",
                access=access,
                refresh=refresh,
            )
        else:
            with pytest.raises(TokenError) as refused:
                oauth_provider._commit_token_exchange(
                    grant_key=f"{REFRESH_PREFIX}old-refresh",
                    grant_kind="refresh",
                    grant_token="old-refresh",
                    access=access,
                    refresh=refresh,
                )
            assert refused.value.error == expected_error

    redis_conn.register_script.assert_called_once_with(
        oauth_provider._COMMIT_EXCHANGE_LUA
    )
    script_mock.assert_called_once()
    call_kwargs = script_mock.call_args.kwargs
    assert len(call_kwargs["keys"]) == 7
    assert call_kwargs["keys"][0] == f"futureagi:1:{REFRESH_PREFIX}old-refresh"
    assert call_kwargs["keys"][1] == f"futureagi:1:{CLIENT_PREFIX}redis-client"
    assert call_kwargs["keys"][2] == f"futureagi:1:{CLIENT_META_PREFIX}redis-client"
    assert call_kwargs["keys"][3] == f"futureagi:1:{CLIENT_OWNER_PREFIX}redis-client"
    assert len(call_kwargs["args"]) == 9


def test_redis_backend_retries_when_owner_appears_without_meta():
    """A concurrent owner claim during Lua commit triggers a bounded retry."""
    script_mock = MagicMock(side_effect=[b"retry", b"ok"])
    redis_conn = MagicMock()
    redis_conn.register_script.return_value = script_mock

    access = FutureAGIAccessToken(
        token="new-access",
        client_id="redis-client-retry",
        scopes=["evaluations"],
        expires_at=int(time.time()) + 3600,
        user_id="second-user",
        organization_id="second-org",
    )
    refresh = FutureAGIRefreshToken(
        token="new-refresh",
        client_id="redis-client-retry",
        scopes=["evaluations"],
        user_id="second-user",
        organization_id="second-org",
    )

    with (
        override_settings(CACHES=REDIS_CACHES),
        patch("django_redis.get_redis_connection", return_value=redis_conn),
    ):
        winning_owner = {
            "owner_user_id": "first-user",
            "owner_organization_id": "first-org",
        }
        encoded_owner = caches["default"].client.encode(winning_owner)
        redis_conn.get.side_effect = [None, None, encoded_owner, None]

        oauth_provider._commit_token_exchange(
            grant_key=f"{REFRESH_PREFIX}old-refresh",
            grant_kind="refresh",
            grant_token="old-refresh",
            access=access,
            refresh=refresh,
        )
        second_args = script_mock.call_args_list[1].kwargs["args"]
        decoded_meta = caches["default"].client.decode(second_args[4])

    assert script_mock.call_count == 2
    assert second_args[8] == "1"
    assert decoded_meta == winning_owner


@pytest.mark.parametrize(
    ("script_outcomes", "expected_error"),
    [
        ([b"grant_missing", b"ok"], None),
        ([b"grant_missing"] * 3, oauth_provider.AccountCheckUnavailable),
        ([b"grant_revoked"], TokenError),
        ([b"client_expired"], TokenError),
    ],
    ids=["evicted-once", "evicted-every-time", "revoked", "client-expired"],
)
def test_redis_backend_puts_an_entry_back_that_the_script_did_not_find(
    script_outcomes, expected_error
):
    """A recorded token's entry can be evicted between the check that it is cached
    and the script. The renewal puts it back and runs the script again. Only a
    revocation or an expired registration refuses the token."""
    previous, refresh = (
        FutureAGIRefreshToken(
            token=token,
            client_id="redis-client",
            scopes=["evaluations"],
            user_id="user-1",
            organization_id="org-1",
        )
        for token in ("old-refresh", "new-refresh")
    )
    access = FutureAGIAccessToken(
        token="new-access",
        client_id="redis-client",
        scopes=["evaluations"],
        expires_at=int(time.time()) + 3600,
        user_id="user-1",
        organization_id="org-1",
    )
    grant_key = f"{REFRESH_PREFIX}{previous.token}"
    cached = {grant_key: previous.model_dump(mode="json")}
    outcomes = list(script_outcomes)

    def run_script(**kwargs):
        outcome = outcomes.pop(0)
        if outcome == b"grant_missing":
            del cached[grant_key]
        return outcome

    redis_conn = MagicMock()
    redis_conn.register_script.return_value = run_script
    redis_conn.get.return_value = None

    def publish():
        oauth_provider._publish_rotation(
            previous=previous, recorded=True, access=access, refresh=refresh
        )

    with (
        override_settings(CACHES=REDIS_CACHES),
        patch("django_redis.get_redis_connection", return_value=redis_conn),
        patch.multiple(
            "django_redis.cache.RedisCache",
            get=lambda self, key: cached.get(key),
            set=lambda self, key, value, timeout: cached.update({key: value}),
        ),
    ):
        if expected_error is None:
            publish()
        else:
            with pytest.raises(expected_error):
                publish()

    assert outcomes == []


@pytest.mark.parametrize(
    ("indexed", "seconds_ago", "expected_error"),
    [
        (True, 120, GrantUnavailableError),
        (False, 5, oauth_provider.AccountCheckUnavailable),
        (False, 120, None),
    ],
    ids=["renewed-there", "may-still-be-renewed-there", "not-renewed-there"],
)
def test_redis_backend_reads_what_an_earlier_release_left(
    indexed, seconds_ago, expected_error
):
    """The entry of a recorded token is gone and a pod of an earlier release wrote a
    spent record. The index of the user's grants and the age of the record, both read
    from Redis, say whether the token is still unused."""

    def mint(**claims):
        return generate_refresh_token(
            "user-1", "org-1", "redis-client", ["evaluations"], **claims
        )

    fields = {
        "client_id": "redis-client",
        "scopes": ["evaluations"],
        "user_id": "user-1",
        "organization_id": "org-1",
        "grant_id": "grant-1",
    }
    previous = FutureAGIRefreshToken(token=mint(grant_id="grant-1"), **fields)
    refresh = FutureAGIRefreshToken(token=mint(grant_id="grant-1"), **fields)
    access = FutureAGIAccessToken(
        token="new-access", expires_at=int(time.time()) + 3600, **fields
    )
    spent_key = oauth_provider._spent_refresh_key(previous.token)
    cached = {spent_key: previous.model_dump(mode="json", exclude={"token"})}
    issued_there = {"grant_id": "grant-1", "refresh_key": f"{REFRESH_PREFIX}{mint()}"}
    index = MagicMock()
    index.smembers.return_value = (
        {json.dumps(issued_there).encode()} if indexed else set()
    )
    redis_conn = MagicMock()
    redis_conn.register_script.return_value = MagicMock(return_value=b"ok")
    redis_conn.get.return_value = None

    def publish():
        oauth_provider._publish_rotation(
            previous=previous, recorded=True, access=access, refresh=refresh
        )

    with (
        override_settings(CACHES=REDIS_CACHES),
        patch("django_redis.get_redis_connection", return_value=redis_conn),
        patch.object(oauth_provider, "_raw_redis_client", return_value=index),
        patch.multiple(
            "django_redis.cache.RedisCache",
            get=lambda self, key: cached.get(key),
            set=lambda self, key, value, timeout: cached.update({key: value}),
            ttl=lambda self, key: REFRESH_TTL - seconds_ago if key == spent_key else 0,
        ),
    ):
        if expected_error is None:
            publish()
        else:
            with pytest.raises(expected_error):
                publish()
        index.smembers.assert_called_once_with(
            cache.make_key(f"{USER_GRANTS_INDEX_PREFIX}user-1")
        )

    published = redis_conn.register_script.return_value.called
    assert published is (expected_error is None)
