"""MCP OAuth tokens cannot be used or refreshed once their user or membership
is no longer active, /revoke still deletes them, and client registration is
limited and attributed."""

import asyncio
import time
from threading import Barrier, Lock
from types import SimpleNamespace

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
from mcp_server.models.connection import MCPConnection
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
from mcp_server.oauth_revocation import ensure_connection_generation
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
    provider = FutureAGIOAuthProvider(frontend_url="https://app.example.com")
    async_to_sync(provider.register_client)(CLIENT)
    return provider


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
        session_hash=user.get_session_auth_hash(),
    )
    return token


def _cached_token(user, token="Y2FjaGVkLWFjY2Vzcw=="):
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


def _cached_refresh(user, token="refresh-1", *, workspace=None):
    connection_id = None
    connection_generation = None
    if workspace is not None:
        connection, _ = MCPConnection.no_workspace_objects.get_or_create(
            user=user,
            workspace=workspace,
            deleted=False,
            defaults={
                "organization": user.organization,
                "is_active": True,
            },
        )
        connection_id = str(connection.id)
        connection_generation = ensure_connection_generation(connection.pk)
    refresh = FutureAGIRefreshToken(
        token=token,
        client_id="client-1",
        scopes=["evaluations"],
        user_id=str(user.id),
        organization_id=str(user.organization_id),
        session_hash=user.get_session_auth_hash(),
        workspace_id=str(workspace.id) if workspace is not None else None,
        connection_id=connection_id,
        connection_generation=connection_generation,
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

    def test_active_user_and_membership_can_refresh(self, provider, user, workspace):
        token = _cached_refresh(user, workspace=workspace)
        refresh = async_to_sync(provider.load_refresh_token)(CLIENT, token)

        issued = async_to_sync(provider.exchange_refresh_token)(
            CLIENT, refresh, ["evaluations"]
        )

        assert issued.refresh_token != token

    @pytest.mark.parametrize("change", [_deactivate_user, _revoke_membership])
    def test_inactive_user_or_membership_cannot_refresh(
        self, provider, user, workspace, change
    ):
        token = _cached_refresh(user, workspace=workspace)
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


@pytest.mark.usefixtures("memory_grants")
class TestAccountCheckConnections:
    def test_connections_are_recycled_around_the_check(self, provider, monkeypatch):
        calls = []
        monkeypatch.setattr(
            oauth_provider, "close_old_connections", lambda: calls.append("close")
        )

        def check(user_id, organization_id, *_args):
            calls.append("check")
            return True

        monkeypatch.setattr(oauth_provider, "_principal_is_active", check)
        monkeypatch.setattr(
            oauth_provider, "_workspace_and_connection_is_active", lambda *args: True
        )

        async_to_sync(provider.exchange_refresh_token)(
            CLIENT, _synthetic_refresh(), ["evaluations"]
        )

        # The rows are written after the check, with the same handling.
        assert calls[:3] == ["close", "check", "close"]
        assert calls.count("check") == 1

    def test_a_database_error_is_a_server_error_and_keeps_the_token(
        self, provider, monkeypatch
    ):
        calls = []
        monkeypatch.setattr(
            oauth_provider, "close_old_connections", lambda: calls.append("close")
        )

        def check(user_id, organization_id, *_args):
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


@pytest.mark.usefixtures("memory_grants")
class TestClientOwner:
    @pytest.fixture(autouse=True)
    def _synthetic_grant_connection(self, monkeypatch):
        # These tests use synthetic user/org ids with no database to pin
        # cache-level client-ownership atomicity.
        monkeypatch.setattr(
            oauth_provider,
            "_grant_connection",
            lambda *args, **kwargs: ("connection-1", "gen-1", None),
        )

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
        """Both exchanges reach the real atomic cache.add for the owner claim
        at the same moment, and exactly one of them wins it."""
        client_id = CLIENT.client_id
        meta_key = _registered_client_meta(client_id)
        owner_key = f"{CLIENT_OWNER_PREFIX}{client_id}"
        codes = [_stored_code(f"code-{user}", user) for user in ("user-a", "user-b")]
        calls = _CacheCalls(
            owner_key=owner_key, claim_barrier=Barrier(2), meta_key=meta_key
        )
        monkeypatch.setattr(oauth_provider, "cache", calls.provider_cache())

        async def exchange(code):
            # Separate ThreadSensitiveContexts model separate ASGI workers,
            # which can race against the shared production Redis cache.
            async with ThreadSensitiveContext():
                return await provider.exchange_authorization_code(CLIENT, code)

        issued = await asyncio.gather(*(exchange(code) for code in codes))

        owner = cache.get(owner_key)
        meta = cache.get(meta_key)
        # Every claim went through the intercepted add, exactly one stored the
        # owner key, and every code was consumed by exactly one DEL.
        calls.assert_claims(2, owner_set=owner is not None)
        calls.assert_owner_writes(owner, meta_writes=2)
        calls.assert_code_deletes(codes, consumed=2)
        assert len(issued) == 2
        assert owner["owner_user_id"] in {"user-a", "user-b"}
        assert owner["owner_organization_id"] == f"org-{owner['owner_user_id']}"
        assert meta["owner_user_id"] == owner["owner_user_id"]
        assert meta["owner_organization_id"] == owner["owner_organization_id"]

    @pytest.mark.parametrize("failure", ["claim", "metadata"])
    async def test_owner_storage_failure_leaves_code_retryable(
        self, monkeypatch, provider, failure
    ):
        client_id = CLIENT.client_id
        meta_key = _registered_client_meta(client_id)
        owner_key = f"{CLIENT_OWNER_PREFIX}{client_id}"
        code = _stored_code("retryable-code", "user-a", "org-a")
        code_key = f"{CODE_PREFIX}{code.code}"
        code_data = cache.get(code_key)
        message = f"owner {failure} unavailable"
        calls = _CacheCalls(
            owner_key=owner_key,
            fail_claim=message if failure == "claim" else None,
            meta_key=meta_key,
            fail_meta=message if failure == "metadata" else None,
        )
        monkeypatch.setattr(oauth_provider, "cache", calls.provider_cache())

        with pytest.raises(RuntimeError, match=message):
            await provider.exchange_authorization_code(CLIENT, code)

        assert cache.get(code_key) == code_data
        assert calls.token_writes == []
        assert calls.code_deletes == []
        assert cache.get(meta_key).get("owner_user_id") is None
        if failure == "claim":
            assert calls.claim_attempts == 1
            assert calls.claim_results == []
            assert cache.get(owner_key) is None
        else:
            calls.assert_claims(1, owner_set=cache.get(owner_key) is not None)
            assert cache.get(owner_key) == {
                "owner_user_id": "user-a",
                "owner_organization_id": "org-a",
            }

        # The same still-cached code completes once storage recovers.
        retry = _CacheCalls(owner_key=owner_key, meta_key=meta_key)
        monkeypatch.setattr(oauth_provider, "cache", retry.provider_cache())
        issued = await provider.exchange_authorization_code(CLIENT, code)

        # A claim already stored by the failed attempt is reused, not re-added.
        retry.assert_claims(
            1 if failure == "claim" else 0,
            owner_set=cache.get(owner_key) is not None,
        )
        retry.assert_code_deletes([code], consumed=1)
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
        meta_key = _registered_client_meta(client_id)
        owner_key = f"{CLIENT_OWNER_PREFIX}{client_id}"
        code = _stored_code("duplicate-code", "user-a", "org-a")
        calls = _CacheCalls(
            owner_key=owner_key, claim_barrier=Barrier(2), meta_key=meta_key
        )
        monkeypatch.setattr(oauth_provider, "cache", calls.provider_cache())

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

        calls.assert_claims(2, owner_set=cache.get(owner_key) is not None)
        calls.assert_owner_writes(cache.get(owner_key), meta_writes=2)
        # Both submissions tried to consume the code; one DEL removed it.
        calls.assert_code_deletes([code, code], consumed=1)
        assert len(refused) == 1
        assert refused[0].error == "invalid_grant"
        assert len(issued) == 1
        assert cache.get(owner_key) == {
            "owner_user_id": "user-a",
            "owner_organization_id": "org-a",
        }
        meta = cache.get(meta_key)
        assert meta["owner_user_id"] == "user-a"
        assert meta["owner_organization_id"] == "org-a"


def _registered_client_meta(client_id):
    meta_key = f"{CLIENT_META_PREFIX}{client_id}"
    cache.set(
        meta_key,
        {"registered_at": int(time.time()), "source": "source-hash"},
        CLIENT_TTL,
    )
    return meta_key


def _stored_code(code_value, user_id, organization_id=None):
    code = FutureAGIAuthorizationCode(
        code=code_value,
        scopes=["evaluations"],
        expires_at=time.time() + 600,
        client_id=CLIENT.client_id,
        code_challenge="challenge-value",
        redirect_uri="https://client.example.com/callback",
        redirect_uri_provided_explicitly=True,
        user_id=user_id,
        organization_id=organization_id or f"org-{user_id}",
    )
    cache.set(f"{CODE_PREFIX}{code.code}", code.model_dump(mode="json"), 600)
    return code


class _CacheCalls:
    """Records, and optionally fails or synchronizes, the provider's owner
    claim, owner-metadata write, code DEL and token writes.

    It replaces ``mcp_server.oauth_provider.cache``, not a backend class or
    instance: other tests can leave an instance attribute on the shared cache
    (a monkeypatch undo on ``django.core.cache.cache`` does), which would hide
    a class-level patch. Each operation is looked up on ``caches["default"]``
    when it is called, in the calling thread, as ``django.core.cache.cache``
    does, so the real per-thread backend runs underneath.
    """

    def __init__(
        self,
        *,
        owner_key,
        claim_barrier=None,
        fail_claim=None,
        meta_key=None,
        fail_meta=None,
    ):
        self.owner_key = owner_key
        self.claim_barrier = claim_barrier
        self.fail_claim = fail_claim
        self.meta_key = meta_key
        self.fail_meta = fail_meta
        self.lock = Lock()
        self.claim_attempts = 0
        self.claim_results = []
        self.code_deletes = []
        self.token_writes = []
        self.owner_writes = []
        self.meta_writes = []

    def provider_cache(self):
        return _ProviderCache(self)

    def add(self, key, value, *args, **kwargs):
        real_add = caches["default"].add
        if key != self.owner_key:
            return real_add(key, value, *args, **kwargs)
        with self.lock:
            self.claim_attempts += 1
        if self.fail_claim:
            raise RuntimeError(self.fail_claim)
        if self.claim_barrier is not None:
            # Both claimants arrive before either runs the real add; a bounded
            # wait fails a lone claimant instead of hanging.
            self.claim_barrier.wait(timeout=5)
        added = real_add(key, value, *args, **kwargs)
        with self.lock:
            self.claim_results.append(added)
        return added

    def set(self, key, value, *args, **kwargs):
        if key.startswith((ACCESS_PREFIX, REFRESH_PREFIX)):
            with self.lock:
                self.token_writes.append(key)
        if key == self.owner_key:
            with self.lock:
                self.owner_writes.append(("set", value))
        if self.fail_meta and key == self.meta_key:
            raise RuntimeError(self.fail_meta)
        if key == self.meta_key:
            with self.lock:
                self.meta_writes.append(dict(value))
        return caches["default"].set(key, value, *args, **kwargs)

    def delete(self, key, *args, **kwargs):
        if key == self.owner_key:
            with self.lock:
                self.owner_writes.append(("delete", None))
        deleted = caches["default"].delete(key, *args, **kwargs)
        if key.startswith(CODE_PREFIX):
            with self.lock:
                self.code_deletes.append((key, deleted))
        return deleted

    def assert_claims(self, expected, *, owner_set):
        assert self.claim_attempts == expected, (
            f"{self.claim_attempts} owner claims reached the intercepted add, "
            f"expected {expected}: the claim bypassed cache.add"
        )
        assert len(self.claim_results) == expected
        # One intercepted add stored the owner key; with no add this call, an
        # earlier attempt's claim is the one that stands.
        assert self.claim_results.count(True) == (1 if expected else 0)
        assert owner_set, "no owner claim is stored"

    def assert_owner_writes(self, owner, *, meta_writes):
        # The owner key is written only by the atomic add; a later set or
        # delete would let the last writer replace the claimed owner.
        assert self.owner_writes == [], (
            f"owner key changed outside cache.add: {self.owner_writes}"
        )
        # Every exchange mirrors the claimed winner into the client record,
        # never its own proposal, whichever write lands last.
        assert len(self.meta_writes) == meta_writes
        for written in self.meta_writes:
            assert written["owner_user_id"] == owner["owner_user_id"]
            assert written["owner_organization_id"] == owner["owner_organization_id"]

    def assert_code_deletes(self, codes, *, consumed):
        keys = sorted(f"{CODE_PREFIX}{code.code}" for code in codes)
        assert sorted(key for key, _ in self.code_deletes) == keys, (
            f"code DELs {self.code_deletes} do not match the exchanges"
        )
        assert [deleted for _, deleted in self.code_deletes].count(True) == consumed
        for key in set(keys):
            assert cache.get(key) is None


class _ProviderCache:
    """Stands in for ``mcp_server.oauth_provider.cache``. add, set and delete
    go through the recorder; anything else resolves on ``caches["default"]``
    at access time, in the calling thread."""

    def __init__(self, calls):
        self._calls = calls

    def add(self, *args, **kwargs):
        return self._calls.add(*args, **kwargs)

    def set(self, *args, **kwargs):
        return self._calls.set(*args, **kwargs)

    def delete(self, *args, **kwargs):
        return self._calls.delete(*args, **kwargs)

    def __getattr__(self, name):
        return getattr(caches["default"], name)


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


# The registration tests connect from this proxy and list it in
# AUTH_TRUSTED_PROXY_CIDRS, so X-Forwarded-For names each source.
_PROXY = ("10.0.0.1", 50000)


def _proxied_transport(monkeypatch):
    return httpx.ASGITransport(app=_app(monkeypatch), client=_PROXY)


class TestRegistrationLimit:
    @pytest.fixture(autouse=True)
    def _listed_proxy(self, settings, monkeypatch):
        monkeypatch.delenv("AUTH_TRUSTED_PROXY_CIDRS", raising=False)
        settings.AUTH_TRUSTED_PROXY_CIDRS = f"{_PROXY[0]}/32"

    async def test_per_source_limit(self, monkeypatch):
        monkeypatch.setattr(oauth_registration_limit, "PER_SOURCE_LIMIT", 2)
        transport = _proxied_transport(monkeypatch)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://testserver"
        ) as http:
            statuses = [
                (await _register(http, "203.0.113.7")).status_code for _ in range(3)
            ]
            other = await _register(http, "198.51.100.4")

        assert statuses == [201, 201, 429]
        assert other.status_code == 201

    async def test_forwarded_header_names_no_source_without_a_listed_proxy(
        self, monkeypatch, settings
    ):
        settings.AUTH_TRUSTED_PROXY_CIDRS = ""
        monkeypatch.setattr(oauth_registration_limit, "PER_SOURCE_LIMIT", 1)
        transport = _proxied_transport(monkeypatch)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://testserver"
        ) as http:
            first = await _register(http, "203.0.113.7")
            second = await _register(http, "198.51.100.4")

        assert (first.status_code, second.status_code) == (201, 429)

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
        transport = _proxied_transport(monkeypatch)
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

    def test_rollover_race_counts_against_winning_window_on_source_limit(
        self, monkeypatch
    ):
        source_key = f"{oauth_registration_limit._SOURCE_KEY}source-a"
        fake_cache = _RolloverCache(race_key=source_key, peer_wins=True)
        monkeypatch.setattr(oauth_registration_limit, "cache", fake_cache)
        monkeypatch.setattr(oauth_registration_limit, "PER_SOURCE_LIMIT", 1)

        assert not oauth_registration_limit.admit("source-a")
        assert fake_cache.counts[source_key] == 2
        assert oauth_registration_limit._TOTAL_KEY not in fake_cache.counts

        # With quota 2, the racing attempt takes slot 2 so the next is denied.
        fake_cache_two = _RolloverCache(race_key=source_key, peer_wins=True)
        monkeypatch.setattr(oauth_registration_limit, "cache", fake_cache_two)
        monkeypatch.setattr(oauth_registration_limit, "PER_SOURCE_LIMIT", 2)

        assert oauth_registration_limit.admit("source-a")
        assert fake_cache_two.counts[source_key] == 2
        assert not oauth_registration_limit.admit("source-a")
        assert fake_cache_two.counts[source_key] == 3

    def test_rollover_race_counts_against_winning_window_on_total_limit(
        self, monkeypatch
    ):
        fake_cache = _RolloverCache(
            race_key=oauth_registration_limit._TOTAL_KEY, peer_wins=True
        )
        monkeypatch.setattr(oauth_registration_limit, "cache", fake_cache)
        monkeypatch.setattr(oauth_registration_limit, "PER_SOURCE_LIMIT", 10)
        monkeypatch.setattr(oauth_registration_limit, "TOTAL_LIMIT", 1)

        with capture_logs() as logs:
            assert not oauth_registration_limit.admit("source-b")

        assert fake_cache.counts[oauth_registration_limit._TOTAL_KEY] == 2
        limited = [e for e in logs if e["event"] == "mcp_oauth_registration_limited"]
        assert [(e["limit"], e["log_level"]) for e in limited] == [("total", "error")]

    def test_rollover_without_peer_claims_replacement_window(self, monkeypatch):
        source_key = f"{oauth_registration_limit._SOURCE_KEY}source-a"
        fake_cache = _RolloverCache(race_key=source_key, peer_wins=False)
        monkeypatch.setattr(oauth_registration_limit, "cache", fake_cache)
        monkeypatch.setattr(oauth_registration_limit, "PER_SOURCE_LIMIT", 1)

        assert oauth_registration_limit.admit("source-a")
        assert fake_cache.counts[source_key] == 1
        assert not oauth_registration_limit.admit("source-a")
        assert fake_cache.counts[source_key] == 2

    def test_rollover_fails_closed_when_counter_cannot_be_established(
        self, monkeypatch
    ):
        evicting = _AlwaysEvictingCache()
        monkeypatch.setattr(oauth_registration_limit, "cache", evicting)
        monkeypatch.setattr(oauth_registration_limit, "PER_SOURCE_LIMIT", 10)

        with capture_logs() as logs:
            assert not oauth_registration_limit.admit("source-a")

        assert evicting.add_calls == oauth_registration_limit._TAKE_MAX_ATTEMPTS
        assert evicting.incr_calls == oauth_registration_limit._TAKE_MAX_ATTEMPTS
        unavailable = [
            e
            for e in logs
            if e["event"] == "mcp_oauth_registration_counter_unavailable"
        ]
        assert [(e["bucket"], e["log_level"]) for e in unavailable] == [
            ("source", "warning")
        ]

    async def test_rollover_race_returns_429_over_asgi(self, monkeypatch):
        source = oauth_registration_limit._source_hash(
            {"client": _PROXY, "headers": [(b"x-forwarded-for", b"203.0.113.7")]}
        )
        source_key = f"{oauth_registration_limit._SOURCE_KEY}{source}"
        fake_cache = _RolloverCache(race_key=source_key, peer_wins=True)
        monkeypatch.setattr(oauth_registration_limit, "cache", fake_cache)
        monkeypatch.setattr(oauth_registration_limit, "PER_SOURCE_LIMIT", 1)

        transport = _proxied_transport(monkeypatch)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://testserver"
        ) as http:
            response = await _register(http, "203.0.113.7")

        assert response.status_code == 429
        assert response.json()["error"] == "too_many_requests"
        assert fake_cache.counts[source_key] == 2


class _RolloverCache:
    """Fake cache modelling a window expiring between add() and incr()."""

    def __init__(self, *, race_key: str, peer_wins: bool) -> None:
        self._race_key = race_key
        self._peer_wins = peer_wins
        self._phase = "stale"
        self.counts: dict[str, int] = {}
        self._meta: dict[str, object] = {}
        self.add_calls = 0
        self.incr_calls = 0

    def get(self, key: str, default: object = None) -> object:
        if key in self.counts:
            return self.counts[key]
        return self._meta.get(key, default)

    def set(self, key: str, value: object, timeout: int | None = None) -> None:
        self._meta[key] = value

    def delete_many(self, keys) -> None:
        for key in keys:
            self.counts.pop(key, None)
            self._meta.pop(key, None)

    def add(self, key: str, value: int, timeout: int | None = None) -> bool:
        self.add_calls += 1
        if key == self._race_key and self._phase == "stale":
            return False
        if key in self.counts:
            return False
        self.counts[key] = value
        return True

    def incr(self, key: str, delta: int = 1) -> int:
        self.incr_calls += 1
        if key == self._race_key and self._phase == "stale":
            self._phase = "active"
            if self._peer_wins:
                self.counts[key] = 1
            raise ValueError(f"Key '{key}' not found")
        if key not in self.counts:
            raise ValueError(f"Key '{key}' not found")
        self.counts[key] += delta
        return self.counts[key]


class _AlwaysEvictingCache:
    """Fake cache where every add fails and every increment misses."""

    def __init__(self) -> None:
        self.add_calls = 0
        self.incr_calls = 0

    def get(self, key: str, default: object = None) -> object:
        return default

    def set(self, key: str, value: object, timeout: int | None = None) -> None:
        return None

    def delete_many(self, keys) -> None:
        return None

    def add(self, key: str, value: int, timeout: int | None = None) -> bool:
        self.add_calls += 1
        return False

    def incr(self, key: str, delta: int = 1) -> int:
        self.incr_calls += 1
        raise ValueError(f"Key '{key}' not found")


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("code_day", [0, 29], ids=["rotation", "code-exchange"])
async def test_refresh_after_original_registration_expires(
    monkeypatch, user, workspace, code_day
):
    start = time.time()
    day = 0
    cache_clock = SimpleNamespace(time=lambda: start + day * 24 * 3600)
    monkeypatch.setattr("django.core.cache.backends.base.time", cache_clock)
    monkeypatch.setattr("django.core.cache.backends.locmem.time", cache_clock)
    provider = FutureAGIOAuthProvider()
    await provider.register_client(CLIENT)  # Idle control.
    transport = httpx.ASGITransport(app=_app(monkeypatch))
    async with httpx.AsyncClient(
        transport=transport, base_url="http://testserver"
    ) as http:
        registered = await _register(http, "203.0.113.20")
        assert registered.status_code == 201
        credentials = registered.json()
        client_id = credentials["client_id"]
        client = await provider.get_client(client_id)
        registration = cache.get(f"{CLIENT_META_PREFIX}{client_id}")

        async def rotate(token):
            response = await http.post(
                "/token",
                data={
                    "grant_type": "refresh_token",
                    "client_id": client_id,
                    "client_secret": credentials["client_secret"],
                    "refresh_token": token,
                },
            )
            assert response.status_code == 200
            replacement = response.json()["refresh_token"]
            assert replacement and replacement != token
            return replacement

        day = code_day
        code = FutureAGIAuthorizationCode(
            code="consented-code",
            client_id=client_id,
            scopes=["evaluations"],
            expires_at=time.time() + 600,
            code_challenge="challenge-value",
            redirect_uri=client.redirect_uris[0],
            redirect_uri_provided_explicitly=True,
            user_id=str(user.id),
            organization_id=str(workspace.organization_id),
            workspace_id=str(workspace.id),
            session_hash=user.get_session_auth_hash(),
        )
        cache.set(f"{CODE_PREFIX}{code.code}", code.model_dump(mode="json"), 600)
        issued = await provider.exchange_authorization_code(client, code)
        refresh = issued.refresh_token
        if code_day == 0:
            day = 29
            refresh = await rotate(refresh)

        day = 31
        assert await provider.get_client(CLIENT.client_id) is None
        refreshed = await rotate(refresh)
        owner = {
            "owner_user_id": str(user.id),
            "owner_organization_id": str(workspace.organization_id),
        }
        assert cache.get(f"{CLIENT_OWNER_PREFIX}{client_id}") == owner
        meta = cache.get(f"{CLIENT_META_PREFIX}{client_id}")
        assert meta == {**registration, **owner}

        # Still alive right at the end of the 30-day refresh lifetime (day 61).
        day = 61 - 1 / 86400
        assert await provider.get_client(client_id) is not None
        assert cache.get(f"{CLIENT_OWNER_PREFIX}{client_id}") == owner
        assert cache.get(f"{CLIENT_META_PREFIX}{client_id}") == {
            **registration,
            **owner,
        }
        assert await provider.load_refresh_token(client, refreshed) is not None

        # Past the idle deadline, registration and attribution expire, so the
        # grant can no longer be renewed. Only the cache clock moves here; the
        # grant's own expiry is in its row.
        day = 61 + 1 / 86400
        assert await provider.get_client(client_id) is None
        assert cache.get(f"{CLIENT_OWNER_PREFIX}{client_id}") is None
        assert cache.get(f"{CLIENT_META_PREFIX}{client_id}") is None
        expired_resp = await http.post(
            "/token",
            data={
                "grant_type": "refresh_token",
                "client_id": client_id,
                "client_secret": credentials["client_secret"],
                "refresh_token": refreshed,
            },
        )
        assert expired_resp.status_code in {400, 401}
        assert expired_resp.json()["error"] in {
            "invalid_client",
            "invalid_grant",
            "unauthorized_client",
        }
        assert "access_token" not in expired_resp.json()


@pytest.mark.usefixtures("memory_grants")
class TestRefreshDuringAnOutage:
    async def test_the_token_endpoint_answers_5xx_and_keeps_the_token(
        self, monkeypatch
    ):
        checked = []

        def check(user_id, organization_id, *_args):
            checked.append(user_id)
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
        assert checked == [refresh.user_id]
        assert cache.get(f"{REFRESH_PREFIX}{refresh.token}") is not None
