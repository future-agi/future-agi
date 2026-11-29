"""MCP OAuth tokens cannot be used or refreshed once their user or membership
is no longer active, /revoke still deletes them, and client registration is
limited and attributed."""

import asyncio
import time
from threading import Barrier, Lock

import httpx
import pytest
from asgiref.sync import ThreadSensitiveContext, async_to_sync
from django.core.cache import cache, caches
from django.db import OperationalError
from mcp.server.auth.provider import TokenError
from mcp.shared.auth import OAuthClientInformationFull
from structlog.testing import capture_logs

from accounts.models.organization_membership import OrganizationMembership
from mcp_server import oauth_provider, oauth_registration_limit
from mcp_server.oauth_provider import (
    ACCESS_PREFIX,
    CLIENT_META_PREFIX,
    CLIENT_OWNER_PREFIX,
    CLIENT_TTL,
    CODE_PREFIX,
    REFRESH_PREFIX,
    FutureAGIAccessToken,
    FutureAGIAuthorizationCode,
    FutureAGIOAuthProvider,
    FutureAGIRefreshToken,
    _record_client_owner,
)
from mcp_server.oauth_utils import generate_oauth_token


@pytest.fixture(autouse=True)
def _clear_cache():
    cache.clear()
    yield
    cache.clear()


@pytest.fixture(autouse=True)
def _keep_test_connection(monkeypatch):
    # The account check recycles stale connections; inside a test transaction
    # that would close the test's own connection.
    monkeypatch.setattr(oauth_provider, "close_old_connections", lambda: None)


@pytest.fixture
def provider():
    return FutureAGIOAuthProvider(frontend_url="https://app.example.com")


def _deactivate_user(user):
    user.is_active = False
    user.save(update_fields=["is_active"])


def _reactivate_user(user):
    user.is_active = True
    user.save(update_fields=["is_active"])


def _set_membership_active(user, active):
    membership = OrganizationMembership.no_workspace_objects.get(
        user=user, organization=user.organization
    )
    membership.is_active = active
    membership.save(update_fields=["is_active"])


def _revoke_membership(user):
    _set_membership_active(user, False)


def _restore_membership(user):
    _set_membership_active(user, True)


def _signed_token(user):
    token, _ = generate_oauth_token(
        user_id=user.id,
        org_id=user.organization_id,
        workspace_id=None,
        client_id="client-1",
        scope=["evaluations"],
    )
    return token


def _cached_token(user, token="cached-access"):
    access = FutureAGIAccessToken(
        token=token,
        client_id="client-1",
        scopes=["evaluations"],
        expires_at=int(time.time()) + 600,
        user_id=str(user.id),
        organization_id=str(user.organization_id),
    )
    cache.set(f"{ACCESS_PREFIX}{token}", access.model_dump(mode="json"), 600)
    return token


def _cached_refresh(user, token="refresh-1"):
    refresh = FutureAGIRefreshToken(
        token=token,
        client_id="client-1",
        scopes=["evaluations"],
        user_id=str(user.id),
        organization_id=str(user.organization_id),
    )
    cache.set(f"{REFRESH_PREFIX}{token}", refresh.model_dump(mode="json"), 600)
    return token


CLIENT = OAuthClientInformationFull(
    client_id="client-1", redirect_uris=["https://client.example.com/callback"]
)


@pytest.mark.django_db
class TestTokensFollowTheAccount:
    @pytest.mark.parametrize("make_token", [_signed_token, _cached_token])
    def test_active_user_and_membership_load(self, provider, user, make_token):
        loaded = async_to_sync(provider.load_access_token)(make_token(user))
        assert loaded is not None
        assert loaded.user_id == str(user.id)

    @pytest.mark.parametrize("change", [_deactivate_user, _revoke_membership])
    def test_requests_with_an_inactive_user_or_membership_are_refused(
        self, user, workspace, change
    ):
        from mcp_server.mcp_app import _authenticate_via_oauth

        token = _signed_token(user)
        assert _authenticate_via_oauth(token) is not None

        change(user)

        assert _authenticate_via_oauth(token) is None

    def test_active_user_and_membership_can_refresh(self, provider, user):
        token = _cached_refresh(user)
        refresh = async_to_sync(provider.load_refresh_token)(CLIENT, token)

        issued = async_to_sync(provider.exchange_refresh_token)(
            CLIENT, refresh, ["evaluations"]
        )

        assert issued.refresh_token != token

    @pytest.mark.parametrize("change", [_deactivate_user, _revoke_membership])
    def test_inactive_user_or_membership_cannot_refresh(self, provider, user, change):
        token = _cached_refresh(user)
        change(user)
        refresh = async_to_sync(provider.load_refresh_token)(CLIENT, token)

        with pytest.raises(TokenError) as refused:
            async_to_sync(provider.exchange_refresh_token)(
                CLIENT, refresh, ["evaluations"]
            )

        assert refused.value.error == "invalid_grant"
        # Nothing was minted, and the refused token was not rotated.
        assert cache.get(f"{REFRESH_PREFIX}{token}") is not None


@pytest.mark.django_db
class TestRevokeWhileTheAccountIsInactive:
    """/revoke loads a token with load_access_token, then load_refresh_token,
    and deletes whatever loads. The calls below follow that order."""

    @pytest.mark.parametrize(
        "change, undo",
        [
            (_deactivate_user, _reactivate_user),
            (_revoke_membership, _restore_membership),
        ],
    )
    def test_revoked_refresh_token_stays_revoked_after_reactivation(
        self, provider, user, change, undo
    ):
        token = _cached_refresh(user)
        change(user)

        assert async_to_sync(provider.load_access_token)(token) is None
        loaded = async_to_sync(provider.load_refresh_token)(CLIENT, token)
        assert loaded is not None
        async_to_sync(provider.revoke_token)(loaded)
        assert cache.get(f"{REFRESH_PREFIX}{token}") is None

        undo(user)

        assert async_to_sync(provider.load_refresh_token)(CLIENT, token) is None

    @pytest.mark.parametrize("change", [_deactivate_user, _revoke_membership])
    def test_access_token_of_an_inactive_account_is_deleted(
        self, provider, user, change
    ):
        token = _cached_token(user)
        change(user)

        loaded = async_to_sync(provider.load_access_token)(token)
        assert loaded is not None
        async_to_sync(provider.revoke_token)(loaded)

        assert cache.get(f"{ACCESS_PREFIX}{token}") is None


def _synthetic_refresh():
    refresh = FutureAGIRefreshToken(
        token="refresh-9",
        client_id="client-1",
        scopes=["evaluations"],
        user_id="user-1",
        organization_id="org-1",
    )
    cache.set(f"{REFRESH_PREFIX}{refresh.token}", refresh.model_dump(mode="json"), 600)
    return refresh


class TestAccountCheckConnections:
    def test_connections_are_recycled_around_the_check(self, provider, monkeypatch):
        calls = []
        monkeypatch.setattr(
            oauth_provider, "close_old_connections", lambda: calls.append("close")
        )

        def check(user_id, organization_id):
            calls.append("check")
            return True

        monkeypatch.setattr(oauth_provider, "_principal_is_active", check)

        async_to_sync(provider.exchange_refresh_token)(
            CLIENT, _synthetic_refresh(), ["evaluations"]
        )

        assert calls == ["close", "check", "close"]

    def test_a_database_error_is_a_server_error_and_keeps_the_token(
        self, provider, monkeypatch
    ):
        calls = []
        monkeypatch.setattr(
            oauth_provider, "close_old_connections", lambda: calls.append("close")
        )

        def check(user_id, organization_id):
            calls.append("check")
            raise OperationalError("server closed the connection unexpectedly")

        monkeypatch.setattr(oauth_provider, "_principal_is_active", check)
        refresh = _synthetic_refresh()

        with (
            capture_logs() as logs,
            pytest.raises(oauth_provider.AccountCheckUnavailable),
        ):
            async_to_sync(provider.exchange_refresh_token)(
                CLIENT, refresh, ["evaluations"]
            )

        assert calls == ["close", "check", "close"]
        assert cache.get(f"{REFRESH_PREFIX}{refresh.token}") is not None
        assert [
            (e["event"], e["log_level"])
            for e in logs
            if e["event"] == "oauth_refresh_principal_check_unavailable"
        ] == [("oauth_refresh_principal_check_unavailable", "error")]


class TestClientOwner:
    def test_first_account_is_recorded_and_others_are_logged(self):
        _record_client_owner("client-9", "user-a", "org-a")
        with capture_logs() as logs:
            _record_client_owner("client-9", "user-b", "org-b")

        meta = cache.get(f"{CLIENT_META_PREFIX}client-9")
        owner = cache.get(f"{CLIENT_OWNER_PREFIX}client-9")
        assert meta["owner_user_id"] == "user-a"
        assert meta["owner_organization_id"] == "org-a"
        assert owner == {
            "owner_user_id": "user-a",
            "owner_organization_id": "org-a",
        }
        assert [entry["event"] for entry in logs] == [
            "oauth_client_used_by_another_account"
        ]

    async def test_concurrent_code_exchanges_keep_the_atomic_owner(
        self, monkeypatch, provider
    ):
        """Force both exchanges to contend on the real atomic cache.add.

        The bounded barrier fails if only one exchange reaches the claim, and
        the explicit call-count assertion fails if an implementation bypasses
        cache.add (for example, with a get-then-set update).
        """
        client_id = CLIENT.client_id
        meta_key = f"{CLIENT_META_PREFIX}{client_id}"
        owner_key = f"{CLIENT_OWNER_PREFIX}{client_id}"
        cache.set(
            meta_key,
            {"registered_at": int(time.time()), "source": "source-hash"},
            CLIENT_TTL,
        )
        codes = [
            FutureAGIAuthorizationCode(
                code=f"code-{user_id}",
                scopes=["evaluations"],
                expires_at=time.time() + 600,
                client_id=client_id,
                code_challenge="challenge-value",
                redirect_uri="https://client.example.com/callback",
                redirect_uri_provided_explicitly=True,
                user_id=user_id,
                organization_id=f"org-{user_id}",
            )
            for user_id in ("user-a", "user-b")
        ]
        for code in codes:
            cache.set(f"{CODE_PREFIX}{code.code}", code.model_dump(mode="json"), 600)

        claim_barrier = Barrier(2)
        claim_lock = Lock()
        claim_calls = []
        claim_results = []
        original_get = cache.get
        backend_type = type(caches["default"])
        backend_add = backend_type.add

        def synchronized_add(backend, key, value, *args, **kwargs):
            if key != owner_key:
                return backend_add(backend, key, value, *args, **kwargs)
            with claim_lock:
                claim_calls.append(key)
            # Both workers must arrive before either performs the real add.
            # A bounded wait makes partial contention fail without hanging.
            claim_barrier.wait(timeout=5)
            added = backend_add(backend, key, value, *args, **kwargs)
            with claim_lock:
                claim_results.append(added)
            return added

        # Patch the backend method so each thread-local cache instance pauses
        # before its real add; the atomic primitive itself is not mocked.
        monkeypatch.setattr(backend_type, "add", synchronized_add)

        async def exchange(code):
            # Separate ThreadSensitiveContexts model separate ASGI workers,
            # which can race against the shared production Redis cache.
            async with ThreadSensitiveContext():
                await provider.exchange_authorization_code(CLIENT, code)

        await asyncio.gather(*(exchange(code) for code in codes))

        owner = original_get(owner_key)
        meta = original_get(meta_key)
        assert claim_calls == [owner_key, owner_key]
        assert sorted(claim_results) == [False, True]
        assert owner["owner_user_id"] in {"user-a", "user-b"}
        assert owner["owner_organization_id"] == f"org-{owner['owner_user_id']}"
        assert meta["owner_user_id"] == owner["owner_user_id"]
        assert meta["owner_organization_id"] == owner["owner_organization_id"]

    @pytest.mark.parametrize("failure", ["claim", "metadata"])
    async def test_owner_storage_failure_leaves_code_retryable(
        self, monkeypatch, provider, failure
    ):
        client_id = CLIENT.client_id
        code = FutureAGIAuthorizationCode(
            code="retryable-code",
            scopes=["evaluations"],
            expires_at=time.time() + 600,
            client_id=client_id,
            code_challenge="challenge-value",
            redirect_uri="https://client.example.com/callback",
            redirect_uri_provided_explicitly=True,
            user_id="user-a",
            organization_id="org-a",
        )
        code_key = f"{CODE_PREFIX}{code.code}"
        owner_key = f"{CLIENT_OWNER_PREFIX}{client_id}"
        meta_key = f"{CLIENT_META_PREFIX}{client_id}"
        cache.set(
            meta_key,
            {"registered_at": int(time.time()), "source": "source-hash"},
            CLIENT_TTL,
        )
        code_data = code.model_dump(mode="json")
        cache.set(code_key, code_data, 600)

        backend_type = type(caches["default"])
        backend_add = backend_type.add
        backend_set = backend_type.set
        token_writes = []
        message = f"owner {failure} unavailable"

        def fail_owner_claim(backend, key, value, *args, **kwargs):
            if failure == "claim" and key == owner_key:
                raise RuntimeError(message)
            return backend_add(backend, key, value, *args, **kwargs)

        def fail_owner_metadata(backend, key, value, *args, **kwargs):
            if key.startswith((ACCESS_PREFIX, REFRESH_PREFIX)):
                token_writes.append(key)
            if failure == "metadata" and key == meta_key:
                raise RuntimeError(message)
            return backend_set(backend, key, value, *args, **kwargs)

        monkeypatch.setattr(backend_type, "add", fail_owner_claim)
        monkeypatch.setattr(backend_type, "set", fail_owner_metadata)

        with pytest.raises(RuntimeError, match=message):
            await provider.exchange_authorization_code(CLIENT, code)

        assert cache.get(code_key) == code_data
        assert token_writes == []
        assert cache.get(meta_key).get("owner_user_id") is None
        claimed = cache.get(owner_key)
        if failure == "claim":
            assert claimed is None
        else:
            assert claimed == {
                "owner_user_id": "user-a",
                "owner_organization_id": "org-a",
            }

        # Restore the real backend methods and retry the same still-cached code.
        monkeypatch.setattr(backend_type, "add", backend_add)
        monkeypatch.setattr(backend_type, "set", backend_set)
        issued = await provider.exchange_authorization_code(CLIENT, code)

        assert cache.get(code_key) is None
        assert cache.get(owner_key) == {
            "owner_user_id": "user-a",
            "owner_organization_id": "org-a",
        }
        meta = cache.get(meta_key)
        assert meta["owner_user_id"] == "user-a"
        assert meta["owner_organization_id"] == "org-a"
        assert cache.get(f"{ACCESS_PREFIX}{issued.access_token}") is not None
        assert cache.get(f"{REFRESH_PREFIX}{issued.refresh_token}") is not None

    async def test_duplicate_code_losing_the_delete_keeps_the_same_owner(
        self, monkeypatch, provider
    ):
        client_id = CLIENT.client_id
        code = FutureAGIAuthorizationCode(
            code="duplicate-code",
            scopes=["evaluations"],
            expires_at=time.time() + 600,
            client_id=client_id,
            code_challenge="challenge-value",
            redirect_uri="https://client.example.com/callback",
            redirect_uri_provided_explicitly=True,
            user_id="user-a",
            organization_id="org-a",
        )
        code_key = f"{CODE_PREFIX}{code.code}"
        owner_key = f"{CLIENT_OWNER_PREFIX}{client_id}"
        meta_key = f"{CLIENT_META_PREFIX}{client_id}"
        cache.set(
            meta_key,
            {"registered_at": int(time.time()), "source": "source-hash"},
            CLIENT_TTL,
        )
        cache.set(code_key, code.model_dump(mode="json"), 600)

        claim_barrier = Barrier(2)
        claim_lock = Lock()
        claim_calls = []
        claim_results = []
        backend_type = type(caches["default"])
        backend_add = backend_type.add

        def synchronized_add(backend, key, value, *args, **kwargs):
            if key != owner_key:
                return backend_add(backend, key, value, *args, **kwargs)
            with claim_lock:
                claim_calls.append(key)
            claim_barrier.wait(timeout=5)
            added = backend_add(backend, key, value, *args, **kwargs)
            with claim_lock:
                claim_results.append(added)
            return added

        monkeypatch.setattr(backend_type, "add", synchronized_add)

        async def exchange_duplicate():
            async with ThreadSensitiveContext():
                return await provider.exchange_authorization_code(CLIENT, code)

        outcomes = await asyncio.gather(
            exchange_duplicate(), exchange_duplicate(), return_exceptions=True
        )
        refused = [outcome for outcome in outcomes if isinstance(outcome, TokenError)]
        issued = [
            outcome for outcome in outcomes if not isinstance(outcome, BaseException)
        ]

        assert claim_calls == [owner_key, owner_key]
        assert sorted(claim_results) == [False, True]
        assert len(refused) == 1
        assert refused[0].error == "invalid_grant"
        assert len(issued) == 1
        assert cache.get(code_key) is None
        assert cache.get(owner_key) == {
            "owner_user_id": "user-a",
            "owner_organization_id": "org-a",
        }
        meta = cache.get(meta_key)
        assert meta["owner_user_id"] == "user-a"
        assert meta["owner_organization_id"] == "org-a"


REGISTRATION = {
    "redirect_uris": ["https://client.example.com/callback"],
    "token_endpoint_auth_method": "client_secret_post",
    "grant_types": ["authorization_code", "refresh_token"],
    "response_types": ["code"],
    "client_name": "Synthetic MCP client",
}


def _app(monkeypatch):
    from mcp_server import mcp_app

    monkeypatch.setattr(mcp_app, "_oauth_app", None)
    return mcp_app.get_mcp_oauth_app()


async def _register(http, source):
    return await http.post(
        "/register", json=REGISTRATION, headers={"X-Forwarded-For": source}
    )


class TestRegistrationLimit:
    async def test_per_source_limit(self, monkeypatch):
        monkeypatch.setattr(oauth_registration_limit, "PER_SOURCE_LIMIT", 2)
        transport = httpx.ASGITransport(app=_app(monkeypatch))
        async with httpx.AsyncClient(
            transport=transport, base_url="http://testserver"
        ) as http:
            statuses = [
                (await _register(http, "203.0.113.7")).status_code for _ in range(3)
            ]
            other = await _register(http, "198.51.100.4")

        assert statuses == [201, 201, 429]
        assert other.status_code == 201

    def test_each_tripped_limit_is_logged(self, monkeypatch):
        monkeypatch.setattr(oauth_registration_limit, "PER_SOURCE_LIMIT", 1)
        monkeypatch.setattr(oauth_registration_limit, "TOTAL_LIMIT", 2)
        with capture_logs() as logs:
            assert oauth_registration_limit.admit("source-a")
            assert not oauth_registration_limit.admit("source-a")
            assert oauth_registration_limit.admit("source-b")
            assert not oauth_registration_limit.admit("source-c")

        limited = [e for e in logs if e["event"] == "mcp_oauth_registration_limited"]
        assert [(e["limit"], e["log_level"]) for e in limited] == [
            ("source", "warning"),
            ("total", "error"),
        ]

    async def test_total_limit(self, monkeypatch):
        monkeypatch.setattr(oauth_registration_limit, "TOTAL_LIMIT", 2)
        transport = httpx.ASGITransport(app=_app(monkeypatch))
        async with httpx.AsyncClient(
            transport=transport, base_url="http://testserver"
        ) as http:
            statuses = [
                (await _register(http, f"203.0.113.{n}")).status_code
                for n in range(1, 4)
            ]

        assert statuses == [201, 201, 429]

    async def test_refusal_is_an_oauth_error_with_retry_after(self, monkeypatch):
        monkeypatch.setattr(oauth_registration_limit, "PER_SOURCE_LIMIT", 0)
        transport = httpx.ASGITransport(app=_app(monkeypatch))
        async with httpx.AsyncClient(
            transport=transport, base_url="http://testserver"
        ) as http:
            response = await _register(http, "203.0.113.9")

        assert response.status_code == 429
        assert response.json()["error"] == "too_many_requests"
        assert int(response.headers["retry-after"]) > 0

    async def test_registered_client_records_its_source(self, monkeypatch):
        transport = httpx.ASGITransport(app=_app(monkeypatch))
        async with httpx.AsyncClient(
            transport=transport, base_url="http://testserver"
        ) as http:
            first = (await _register(http, "203.0.113.7")).json()
            second = (await _register(http, "198.51.100.4")).json()

        first_meta = cache.get(f"{CLIENT_META_PREFIX}{first['client_id']}")
        second_meta = cache.get(f"{CLIENT_META_PREFIX}{second['client_id']}")
        assert first_meta["source"] and second_meta["source"]
        assert first_meta["source"] != second_meta["source"]
        assert "203.0.113.7" not in str(first_meta)

    async def test_other_routes_are_not_counted(self, monkeypatch):
        monkeypatch.setattr(oauth_registration_limit, "PER_SOURCE_LIMIT", 0)
        transport = httpx.ASGITransport(app=_app(monkeypatch))
        async with httpx.AsyncClient(
            transport=transport, base_url="http://testserver"
        ) as http:
            response = await http.get("/.well-known/oauth-authorization-server")

        assert response.status_code == 200


class TestRefreshDuringAnOutage:
    async def test_the_token_endpoint_answers_5xx_and_keeps_the_token(
        self, monkeypatch
    ):
        def check(user_id, organization_id):
            raise OperationalError("server closed the connection unexpectedly")

        monkeypatch.setattr(oauth_provider, "_principal_is_active", check)
        transport = httpx.ASGITransport(
            app=_app(monkeypatch), raise_app_exceptions=False
        )
        async with httpx.AsyncClient(
            transport=transport, base_url="http://testserver"
        ) as http:
            client = (await _register(http, "203.0.113.20")).json()
            refresh = FutureAGIRefreshToken(
                token="refresh-outage",
                client_id=client["client_id"],
                scopes=["evaluations"],
                user_id="00000000-0000-4000-8000-000000000001",
                organization_id="00000000-0000-4000-8000-000000000002",
            )
            cache.set(
                f"{REFRESH_PREFIX}{refresh.token}", refresh.model_dump(mode="json"), 600
            )
            response = await http.post(
                "/token",
                data={
                    "grant_type": "refresh_token",
                    "refresh_token": refresh.token,
                    "client_id": client["client_id"],
                    "client_secret": client["client_secret"],
                },
            )

        assert response.status_code >= 500
        assert cache.get(f"{REFRESH_PREFIX}{refresh.token}") is not None
