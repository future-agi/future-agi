"""End-to-end non-e2e tests for MCP OAuth grant-family revocation across refresh
rotation, concurrent refresh races, and ``_mcp_streamable_with_auth`` 401
``WWW-Authenticate`` responses."""

import asyncio
import base64
import hashlib
import time

import httpx
import pytest
from asgiref.sync import sync_to_async
from django.core.cache import cache, caches
from django.utils import timezone
from mcp.server.auth.provider import TokenError
from pydantic import AnyUrl

from mcp_server import mcp_app, oauth_provider
from mcp_server.models import MCPOAuthRefreshToken
from mcp_server.oauth_provider import (
    ACCESS_PREFIX,
    CODE_PREFIX,
    CODE_TTL,
    REFRESH_PREFIX,
    REFRESH_TTL,
    REVOKED_GRANT_PREFIX,
    FutureAGIAuthorizationCode,
    FutureAGIOAuthProvider,
    _revoked_grant_key,
)
from mcp_server.oauth_utils import (
    decrypt_oauth_token,
    generate_oauth_token,
    hash_refresh_token,
)

pytestmark = pytest.mark.django_db(transaction=True)

PUBLIC_URL = "https://mcp.example.test"
RESOURCE_METADATA_URL = f"{PUBLIC_URL}/.well-known/oauth-protected-resource/mcp"
EXPECTED_WWW_AUTH = f'Bearer resource_metadata="{RESOURCE_METADATA_URL}"'
REDIRECT_URI = "https://client.example.test/callback"
PKCE_VERIFIER = "v" * 64


def _pkce_challenge(verifier: str = PKCE_VERIFIER) -> str:
    digest = hashlib.sha256(verifier.encode()).digest()
    return base64.urlsafe_b64encode(digest).decode().rstrip("=")


def _seed_code(
    client_id: str,
    code_value: str,
    user,
    workspace,
    *,
    scopes: list[str] | None = None,
) -> FutureAGIAuthorizationCode:
    code = FutureAGIAuthorizationCode(
        code=code_value,
        scopes=scopes if scopes is not None else ["context", "evaluations"],
        expires_at=time.time() + CODE_TTL,
        client_id=client_id,
        code_challenge=_pkce_challenge(),
        redirect_uri=AnyUrl(REDIRECT_URI),
        redirect_uri_provided_explicitly=True,
        user_id=str(user.id),
        organization_id=str(user.organization_id),
        workspace_id=str(workspace.id),
        session_hash=user.get_session_auth_hash(),
    )
    cache.set(f"{CODE_PREFIX}{code_value}", code.model_dump(mode="json"), CODE_TTL)
    return code


def _oauth_app(monkeypatch, provider_cls=None):
    monkeypatch.setattr(mcp_app, "_oauth_app", None)
    if provider_cls is not None:
        monkeypatch.setattr(oauth_provider, "FutureAGIOAuthProvider", provider_cls)
    return mcp_app.get_mcp_oauth_app()


async def _register_client(http: httpx.AsyncClient) -> dict:
    resp = await http.post(
        "/register",
        json={
            "redirect_uris": [REDIRECT_URI],
            "token_endpoint_auth_method": "client_secret_post",
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
            "client_name": "Grant Revocation Test Client",
        },
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


async def _exchange_code(
    http: httpx.AsyncClient, client: dict, code_value: str
) -> dict:
    resp = await http.post(
        "/token",
        data={
            "grant_type": "authorization_code",
            "code": code_value,
            "redirect_uri": REDIRECT_URI,
            "client_id": client["client_id"],
            "client_secret": client["client_secret"],
            "code_verifier": PKCE_VERIFIER,
        },
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


async def _post_refresh(
    http: httpx.AsyncClient, client: dict, refresh_token: str
) -> httpx.Response:
    return await http.post(
        "/token",
        data={
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
            "client_id": client["client_id"],
            "client_secret": client["client_secret"],
        },
    )


async def _post_revoke(
    http: httpx.AsyncClient,
    client: dict,
    token: str,
    *,
    token_type_hint: str | None = None,
) -> httpx.Response:
    form = {
        "token": token,
        "client_id": client["client_id"],
        "client_secret": client["client_secret"],
    }
    if token_type_hint is not None:
        form["token_type_hint"] = token_type_hint
    return await http.post("/revoke", data=form)


async def _post_mcp_initialize(
    bearer_token: str | None, *, direct_middleware: bool = False
) -> httpx.Response:
    app = (
        mcp_app._mcp_streamable_with_auth
        if direct_middleware
        else mcp_app.mcp_streamable_with_auth
    )
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
    }
    if bearer_token is not None:
        headers["Authorization"] = f"Bearer {bearer_token}"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://localhost",
    ) as http:
        return await http.post(
            "/mcp",
            headers=headers,
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-06-18",
                    "capabilities": {},
                    "clientInfo": {"name": "test", "version": "1.0"},
                },
            },
        )


def _assert_unauthorized_challenge(resp: httpx.Response) -> None:
    assert resp.status_code == 401, resp.text
    body = resp.json()
    assert body["error"] == "invalid_token"
    assert body["error_description"] == "Invalid or expired token"
    assert resp.headers["WWW-Authenticate"] == EXPECTED_WWW_AUTH


class _FailOnKeyCache:
    """Fail each ``set`` call targeting ``key`` until ``restored`` is set. All other
    calls pass through."""

    def __init__(self, key: str):
        self.key = key
        self.failed = False
        self.restored = False

    def set(self, key, value, timeout=None, *args, **kwargs):
        if key == self.key and not self.restored:
            self.failed = True
            raise ConnectionError("cache unavailable")
        return caches["default"].set(key, value, timeout, *args, **kwargs)

    def __getattr__(self, name):
        return getattr(caches["default"], name)


class _FailGetOnPrefixCache:
    """Raise ConnectionError when reading keys under ``prefix``."""

    def __init__(self, prefix: str):
        self.prefix = prefix

    def get(self, key, *args, **kwargs):
        if isinstance(key, str) and key.startswith(self.prefix):
            raise ConnectionError("grant cache unavailable")
        return caches["default"].get(key, *args, **kwargs)

    def __getattr__(self, name):
        return getattr(caches["default"], name)


class _RecordingCache:
    """Record timeouts passed to ``set`` while delegating to the real cache."""

    def __init__(self):
        self.timeouts: dict[str, int | None] = {}

    def set(self, key, value, timeout=None, *args, **kwargs):
        self.timeouts[key] = timeout
        return caches["default"].set(key, value, timeout, *args, **kwargs)

    def __getattr__(self, name):
        return getattr(caches["default"], name)


@pytest.fixture(autouse=True)
def _configure_mcp_apps(settings, monkeypatch):
    settings.CLOUD_DEPLOYMENT = ""
    settings.FI_API_PUBLIC_URL = PUBLIC_URL
    settings.MCP_SERVER_HOST = None
    monkeypatch.delenv("MCP_SERVER_BASE_URL", raising=False)
    for attr in ("_oauth_app", "_streamable_app", "_session_manager"):
        monkeypatch.setattr(mcp_app, attr, None)
    cache.clear()
    yield
    mcp_app._clear_context()
    cache.clear()


class TestGrantFamilyRevocationHTTPFlow:
    async def test_revoking_rotated_refresh_token_ends_older_access_tokens(
        self, monkeypatch, user, workspace
    ):
        """Scenario (a): revoking a rotated refresh token invalidates every
        earlier and current access token of the grant while leaving an
        unrelated grant of the same user and client working."""
        oauth_app = _oauth_app(monkeypatch)
        mcp_app.get_mcp_streamable_app()
        async with (
            mcp_app._session_manager.run(),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=oauth_app),
                base_url=PUBLIC_URL,
            ) as http,
        ):
            client = await _register_client(http)
            _seed_code(client["client_id"], "code-target", user, workspace)
            _seed_code(client["client_id"], "code-control", user, workspace)

            pair1 = await _exchange_code(http, client, "code-target")
            control = await _exchange_code(http, client, "code-control")

            access1 = pair1["access_token"]
            refresh1 = pair1["refresh_token"]
            assert (await _post_mcp_initialize(access1)).status_code == 200

            rot2 = await _post_refresh(http, client, refresh1)
            assert rot2.status_code == 200, rot2.text
            pair2 = rot2.json()
            access2 = pair2["access_token"]
            refresh2 = pair2["refresh_token"]

            rot3 = await _post_refresh(http, client, refresh2)
            assert rot3.status_code == 200, rot3.text
            pair3 = rot3.json()
            access3 = pair3["access_token"]
            refresh3 = pair3["refresh_token"]

            # All three access tokens share the same grant id; the control grant
            # has its own distinct grant id.
            grant_id = decrypt_oauth_token(access1)["grant_id"]
            assert grant_id
            assert decrypt_oauth_token(access2)["grant_id"] == grant_id
            assert decrypt_oauth_token(access3)["grant_id"] == grant_id
            control_grant_id = decrypt_oauth_token(control["access_token"])["grant_id"]
            assert control_grant_id and control_grant_id != grant_id

            revoked = await _post_revoke(
                http, client, refresh3, token_type_hint="refresh_token"
            )
            assert revoked.status_code == 200, revoked.text

            # Every access token in the grant (including the older still-live
            # access1 and a base64-respelled copy of it) is immediately refused.
            for token in (access1, f"{access1}!", access2, access3):
                _assert_unauthorized_challenge(await _post_mcp_initialize(token))

            # The revoked refresh token cannot refresh either.
            again = await _post_refresh(http, client, refresh3)
            assert again.status_code == 400
            assert again.json()["error"] == "invalid_grant"

            # Unrelated grant for the same user/client stays usable.
            control_mcp = await _post_mcp_initialize(control["access_token"])
            assert control_mcp.status_code == 200
            control_rot = await _post_refresh(http, client, control["refresh_token"])
            assert control_rot.status_code == 200, control_rot.text

        provider = FutureAGIOAuthProvider()
        sdk_client = await provider.get_client(client["client_id"])
        assert sdk_client is not None
        assert await provider.load_access_token(access1) is None
        assert await provider.load_access_token(access2) is None
        assert await provider.load_access_token(access3) is None
        assert await provider.load_refresh_token(sdk_client, refresh3) is None

    @pytest.mark.parametrize(
        "evict_old_access_cache",
        [False, True],
        ids=["cached-access", "evicted-access-decrypt-fallback"],
    )
    async def test_revoking_older_access_token_ends_newer_refresh_and_access(
        self, monkeypatch, user, workspace, evict_old_access_cache
    ):
        """Scenario (b): revoking an older access token invalidates the newer
        rotated refresh token and newer access token, even if the older access
        token was evicted from cache and loaded via Fernet decryption."""
        oauth_app = _oauth_app(monkeypatch)
        mcp_app.get_mcp_streamable_app()
        async with (
            mcp_app._session_manager.run(),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=oauth_app),
                base_url=PUBLIC_URL,
            ) as http,
        ):
            client = await _register_client(http)
            _seed_code(client["client_id"], "code-older", user, workspace)
            _seed_code(client["client_id"], "code-other", user, workspace)

            pair1 = await _exchange_code(http, client, "code-older")
            control = await _exchange_code(http, client, "code-other")

            access1 = pair1["access_token"]
            rot2 = await _post_refresh(http, client, pair1["refresh_token"])
            assert rot2.status_code == 200, rot2.text
            pair2 = rot2.json()
            access2 = pair2["access_token"]
            refresh2 = pair2["refresh_token"]

            assert (await _post_mcp_initialize(access2)).status_code == 200

            if evict_old_access_cache:
                cache.delete(f"{ACCESS_PREFIX}{access1}")

            revoked = await _post_revoke(
                http, client, access1, token_type_hint="access_token"
            )
            assert revoked.status_code == 200, revoked.text

            # Newer 30-day refresh token is immediately unusable.
            refresh_resp = await _post_refresh(http, client, refresh2)
            assert refresh_resp.status_code == 400
            assert refresh_resp.json()["error"] == "invalid_grant"

            # Both older and newer access tokens are immediately unusable.
            _assert_unauthorized_challenge(await _post_mcp_initialize(access1))
            _assert_unauthorized_challenge(await _post_mcp_initialize(access2))

            # Unrelated grant for the same user/client stays usable.
            control_mcp = await _post_mcp_initialize(control["access_token"])
            assert control_mcp.status_code == 200
            control_rot = await _post_refresh(http, client, control["refresh_token"])
            assert control_rot.status_code == 200, control_rot.text

    @pytest.mark.parametrize(
        "hint", ["refresh_token", None], ids=["refresh-hint", "no-hint"]
    )
    async def test_revoking_older_rotated_refresh_token_ends_grant(
        self, monkeypatch, user, workspace, hint
    ):
        """Revoking an older refresh token that rotation already consumed still
        ends the grant: the newer refresh token and access token stop working
        while an unrelated grant keeps working."""
        oauth_app = _oauth_app(monkeypatch)
        mcp_app.get_mcp_streamable_app()
        async with (
            mcp_app._session_manager.run(),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=oauth_app),
                base_url=PUBLIC_URL,
            ) as http,
        ):
            client = await _register_client(http)
            _seed_code(client["client_id"], "code-spent", user, workspace)
            _seed_code(client["client_id"], "code-spent-other", user, workspace)
            pair1 = await _exchange_code(http, client, "code-spent")
            control = await _exchange_code(http, client, "code-spent-other")
            refresh1 = pair1["refresh_token"]

            rot2 = await _post_refresh(http, client, refresh1)
            assert rot2.status_code == 200, rot2.text
            pair2 = rot2.json()
            access2 = pair2["access_token"]
            refresh2 = pair2["refresh_token"]
            assert (await _post_mcp_initialize(access2)).status_code == 200

            # The consumed token cannot be replayed on /token.
            replay = await _post_refresh(http, client, refresh1)
            assert replay.status_code == 400
            assert replay.json()["error"] == "invalid_grant"

            revoked = await _post_revoke(http, client, refresh1, token_type_hint=hint)
            assert revoked.status_code == 200, revoked.text

            refresh_resp = await _post_refresh(http, client, refresh2)
            assert refresh_resp.status_code == 400
            assert refresh_resp.json()["error"] == "invalid_grant"
            for token in (pair1["access_token"], access2):
                _assert_unauthorized_challenge(await _post_mcp_initialize(token))

            control_mcp = await _post_mcp_initialize(control["access_token"])
            assert control_mcp.status_code == 200
            control_rot = await _post_refresh(http, client, control["refresh_token"])
            assert control_rot.status_code == 200, control_rot.text

    async def test_mcp_streamable_with_auth_direct_401_and_www_authenticate(
        self, monkeypatch, user, workspace
    ):
        """Non-e2e test of ``_mcp_streamable_with_auth`` asserting 401 and
        exact ``WWW-Authenticate`` for revoked tokens across rotation."""
        oauth_app = _oauth_app(monkeypatch)
        mcp_app.get_mcp_streamable_app()
        async with (
            mcp_app._session_manager.run(),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=oauth_app),
                base_url=PUBLIC_URL,
            ) as http,
        ):
            client = await _register_client(http)
            _seed_code(client["client_id"], "code-direct", user, workspace)
            pair1 = await _exchange_code(http, client, "code-direct")
            rot2 = await _post_refresh(http, client, pair1["refresh_token"])
            assert rot2.status_code == 200, rot2.text
            pair2 = rot2.json()

            before = await _post_mcp_initialize(
                pair1["access_token"], direct_middleware=True
            )
            assert before.status_code == 200, before.text

            revoked = await _post_revoke(
                http, client, pair2["refresh_token"], token_type_hint="refresh_token"
            )
            assert revoked.status_code == 200, revoked.text

            for bearer in (pair1["access_token"], pair2["access_token"]):
                resp = await _post_mcp_initialize(bearer, direct_middleware=True)
                _assert_unauthorized_challenge(resp)


class TestRefreshRaceAndRevocationGuards:
    async def test_exchange_refresh_token_rechecks_revoke_marker_after_load(
        self, monkeypatch, user, workspace
    ):
        """A refresh record loaded before revocation must still fail with
        invalid_grant when exchange_refresh_token runs."""
        oauth_app = _oauth_app(monkeypatch)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=oauth_app),
            base_url=PUBLIC_URL,
        ) as http:
            client = await _register_client(http)
            _seed_code(client["client_id"], "code-recheck", user, workspace)
            pair1 = await _exchange_code(http, client, "code-recheck")
            rot2 = await _post_refresh(http, client, pair1["refresh_token"])
            assert rot2.status_code == 200, rot2.text
            pair2 = rot2.json()

            provider = FutureAGIOAuthProvider()
            sdk_client = await provider.get_client(client["client_id"])
            assert sdk_client is not None
            loaded_refresh = await provider.load_refresh_token(
                sdk_client, pair2["refresh_token"]
            )
            assert loaded_refresh is not None

            # Revoke the older access token after load_refresh_token succeeded.
            revoked = await _post_revoke(
                http, client, pair1["access_token"], token_type_hint="access_token"
            )
            assert revoked.status_code == 200, revoked.text

            with pytest.raises(TokenError) as exc_info:
                await provider.exchange_refresh_token(
                    sdk_client, loaded_refresh, ["context"]
                )
            assert exc_info.value.error == "invalid_grant"

    async def test_revoke_during_db_principal_check_blocks_refresh(
        self, monkeypatch, user, workspace
    ):
        """A /revoke that completes while the DB account check is running must
        prevent exchange_refresh_token from minting a rotated pair."""
        oauth_app = _oauth_app(monkeypatch)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=oauth_app),
            base_url=PUBLIC_URL,
        ) as http:
            client = await _register_client(http)
            _seed_code(client["client_id"], "code-mid-db", user, workspace)
            pair1 = await _exchange_code(http, client, "code-mid-db")
            grant_id = decrypt_oauth_token(pair1["access_token"])["grant_id"]

            real_check = oauth_provider._principal_is_active_on_fresh_connection

            def revoke_during_check(*args, **kwargs):
                active = real_check(*args, **kwargs)
                oauth_provider._mark_grant_revoked(grant_id)
                return active

            monkeypatch.setattr(
                oauth_provider,
                "_principal_is_active_on_fresh_connection",
                revoke_during_check,
            )

            resp = await _post_refresh(http, client, pair1["refresh_token"])
            assert resp.status_code == 400
            assert resp.json()["error"] == "invalid_grant"
            assert "access_token" not in resp.json()

    async def test_entry_evicted_between_load_and_exchange_still_rotates(
        self, monkeypatch, user, workspace
    ):
        """The cached refresh entry is a copy. Losing it after the load does not
        end the grant: the recorded token rotates once, and only once."""
        oauth_app = _oauth_app(monkeypatch)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=oauth_app),
            base_url=PUBLIC_URL,
        ) as http:
            client = await _register_client(http)
            _seed_code(client["client_id"], "code-evicted", user, workspace)
            pair1 = await _exchange_code(http, client, "code-evicted")

        provider = FutureAGIOAuthProvider()
        sdk_client = await provider.get_client(client["client_id"])
        assert sdk_client is not None
        loaded = await provider.load_refresh_token(sdk_client, pair1["refresh_token"])
        assert loaded is not None

        assert cache.delete(f"{REFRESH_PREFIX}{pair1['refresh_token']}")

        rotated = await provider.exchange_refresh_token(sdk_client, loaded, ["context"])
        assert rotated.refresh_token != pair1["refresh_token"]
        with pytest.raises(TokenError) as exc_info:
            await provider.exchange_refresh_token(sdk_client, loaded, ["context"])
        assert exc_info.value.error == "invalid_grant"

    async def test_token_used_by_another_worker_is_refused(
        self, monkeypatch, user, workspace
    ):
        """A token that another worker used after this one loaded it must raise
        invalid_grant instead of minting a second token pair."""
        oauth_app = _oauth_app(monkeypatch)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=oauth_app),
            base_url=PUBLIC_URL,
        ) as http:
            client = await _register_client(http)
            _seed_code(client["client_id"], "code-used", user, workspace)
            pair1 = await _exchange_code(http, client, "code-used")

        provider = FutureAGIOAuthProvider()
        sdk_client = await provider.get_client(client["client_id"])
        assert sdk_client is not None
        loaded = await provider.load_refresh_token(sdk_client, pair1["refresh_token"])
        assert loaded is not None

        used = MCPOAuthRefreshToken.objects.filter(
            token_hash=hash_refresh_token(pair1["refresh_token"])
        )
        assert await sync_to_async(used.update)(used_at=timezone.now()) == 1

        with pytest.raises(TokenError) as exc_info:
            await provider.exchange_refresh_token(sdk_client, loaded, ["context"])
        assert exc_info.value.error == "invalid_grant"

    async def test_concurrent_refresh_requests_yield_only_one_rotation(
        self, monkeypatch, user, workspace
    ):
        """Two concurrent /token refresh requests for the same refresh token
        must succeed at most once; the loser gets 400 invalid_grant."""
        both_loaded = asyncio.Barrier(2)

        class BarrierRefreshProvider(FutureAGIOAuthProvider):
            async def load_refresh_token(self, client, refresh_token):
                loaded = await super().load_refresh_token(client, refresh_token)
                await asyncio.wait_for(both_loaded.wait(), timeout=10)
                return loaded

        oauth_app = _oauth_app(monkeypatch, BarrierRefreshProvider)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=oauth_app),
            base_url=PUBLIC_URL,
        ) as http:
            client = await _register_client(http)
            _seed_code(client["client_id"], "code-race-rt", user, workspace)
            pair1 = await _exchange_code(http, client, "code-race-rt")

            responses = await asyncio.gather(
                _post_refresh(http, client, pair1["refresh_token"]),
                _post_refresh(http, client, pair1["refresh_token"]),
            )

        statuses = sorted(r.status_code for r in responses)
        assert statuses == [200, 400], [r.text for r in responses]
        loser = next(r for r in responses if r.status_code == 400)
        assert loser.json()["error"] == "invalid_grant"
        assert "access_token" not in loser.json()


class TestGrantMarkerRetryTtlAndFailClosed:
    async def test_retry_after_failed_grant_marker_write_revokes_entire_grant(
        self, monkeypatch, user, workspace
    ):
        """If writing the grant-revoked marker fails on the first /revoke
        attempt, the access token still loads so a retry completes revocation
        for the older access token, newer access token, and newer refresh."""
        oauth_app = _oauth_app(monkeypatch)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=oauth_app),
            base_url=PUBLIC_URL,
        ) as http:
            client = await _register_client(http)
            _seed_code(client["client_id"], "code-retry-grant", user, workspace)
            pair1 = await _exchange_code(http, client, "code-retry-grant")
            rot2 = await _post_refresh(http, client, pair1["refresh_token"])
            assert rot2.status_code == 200, rot2.text
            pair2 = rot2.json()

            grant_id = decrypt_oauth_token(pair1["access_token"])["grant_id"]
            failing = _FailOnKeyCache(_revoked_grant_key(grant_id))
            monkeypatch.setattr(oauth_provider, "cache", failing)

            provider = FutureAGIOAuthProvider()
            loaded = await provider.load_access_token(pair1["access_token"])
            assert loaded is not None
            with pytest.raises(ConnectionError, match="cache unavailable"):
                await provider.revoke_token(loaded)
            assert failing.failed
            failing.restored = True

            # The access token still loads, so a retry finishes the whole grant.
            assert await provider.load_access_token(pair1["access_token"]) is not None
            retry_resp = await _post_revoke(
                http,
                client,
                pair1["access_token"],
                token_type_hint="access_token",
            )
            assert retry_resp.status_code == 200, retry_resp.text

            refresh_resp = await _post_refresh(http, client, pair2["refresh_token"])
            assert refresh_resp.status_code == 400
            assert refresh_resp.json()["error"] == "invalid_grant"

        _assert_unauthorized_challenge(
            await _post_mcp_initialize(pair1["access_token"], direct_middleware=True)
        )
        _assert_unauthorized_challenge(
            await _post_mcp_initialize(pair2["access_token"], direct_middleware=True)
        )

    async def test_grant_revoked_marker_ttl_outlasts_refresh_and_long_access(
        self, monkeypatch, user, workspace
    ):
        """The grant-revoked marker lives at least REFRESH_TTL and outlasts an
        access token whose custom expiry is longer than REFRESH_TTL."""
        long_ttl = REFRESH_TTL + 3600
        grant_id = "grant-long-ttl-test"
        token, expires_at = generate_oauth_token(
            user_id=user.id,
            org_id=user.organization_id,
            workspace_id=workspace.id,
            client_id="ttl-client",
            scope=["context"],
            expires_in=long_ttl,
            grant_id=grant_id,
        )
        recording = _RecordingCache()
        monkeypatch.setattr(oauth_provider, "cache", recording)

        provider = FutureAGIOAuthProvider()
        loaded = await provider.load_access_token(token)
        assert loaded is not None
        assert loaded.grant_id == grant_id
        await provider.revoke_token(loaded)

        grant_key = _revoked_grant_key(grant_id)
        timeout = recording.timeouts[grant_key]
        assert timeout is not None
        assert timeout >= REFRESH_TTL
        assert timeout >= expires_at.timestamp() - time.time()

    async def test_cache_error_on_grant_check_propagates_fail_closed(
        self, monkeypatch, user, workspace
    ):
        """A cache failure while checking the grant-revoked marker must
        propagate rather than authenticating or loading tokens unchecked."""
        oauth_app = _oauth_app(monkeypatch)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=oauth_app),
            base_url=PUBLIC_URL,
        ) as http:
            client = await _register_client(http)
            _seed_code(client["client_id"], "code-cache-err", user, workspace)
            pair1 = await _exchange_code(http, client, "code-cache-err")

        provider = FutureAGIOAuthProvider()
        sdk_client = await provider.get_client(client["client_id"])
        assert sdk_client is not None

        monkeypatch.setattr(
            oauth_provider,
            "cache",
            _FailGetOnPrefixCache(REVOKED_GRANT_PREFIX),
        )

        with pytest.raises(ConnectionError, match="grant cache unavailable"):
            mcp_app._authenticate_via_oauth(pair1["access_token"])

        # Cached load_access_token must not swallow ConnectionError.
        with pytest.raises(ConnectionError, match="grant cache unavailable"):
            await provider.load_access_token(pair1["access_token"])

        # Decrypt-fallback load_access_token must also propagate.
        cache.delete(f"{ACCESS_PREFIX}{pair1['access_token']}")
        with pytest.raises(ConnectionError, match="grant cache unavailable"):
            await provider.load_access_token(pair1["access_token"])

        with pytest.raises(ConnectionError, match="grant cache unavailable"):
            await provider.load_refresh_token(sdk_client, pair1["refresh_token"])
