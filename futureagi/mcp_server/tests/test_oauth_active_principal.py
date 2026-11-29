"""MCP OAuth tokens stop working when their user or membership is no longer
active, and client registration is limited and attributed."""

import time

import httpx
import pytest
from asgiref.sync import async_to_sync
from django.core.cache import cache
from mcp.shared.auth import OAuthClientInformationFull
from structlog.testing import capture_logs

from accounts.models.organization_membership import OrganizationMembership
from mcp_server import oauth_registration_limit
from mcp_server.oauth_provider import (
    ACCESS_PREFIX,
    CLIENT_META_PREFIX,
    REFRESH_PREFIX,
    FutureAGIAccessToken,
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


@pytest.fixture
def provider():
    return FutureAGIOAuthProvider(frontend_url="https://app.example.com")


def _deactivate_user(user):
    user.is_active = False
    user.save(update_fields=["is_active"])


def _revoke_membership(user):
    membership = OrganizationMembership.no_workspace_objects.get(
        user=user, organization=user.organization
    )
    membership.is_active = False
    membership.save(update_fields=["is_active"])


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
class TestAccessTokensFollowTheAccount:
    @pytest.mark.parametrize("make_token", [_signed_token, _cached_token])
    def test_active_user_and_membership_load(self, provider, user, make_token):
        loaded = async_to_sync(provider.load_access_token)(make_token(user))
        assert loaded is not None
        assert loaded.user_id == str(user.id)

    @pytest.mark.parametrize("make_token", [_signed_token, _cached_token])
    @pytest.mark.parametrize("change", [_deactivate_user, _revoke_membership])
    def test_inactive_user_or_membership_is_refused(
        self, provider, user, make_token, change
    ):
        token = make_token(user)
        change(user)
        assert async_to_sync(provider.load_access_token)(token) is None

    def test_refresh_token_is_refused_once_the_user_is_inactive(self, provider, user):
        token = _cached_refresh(user)
        assert async_to_sync(provider.load_refresh_token)(CLIENT, token) is not None

        _deactivate_user(user)

        assert async_to_sync(provider.load_refresh_token)(CLIENT, token) is None

    def test_refresh_token_is_refused_once_the_membership_is_revoked(
        self, provider, user
    ):
        token = _cached_refresh(user)
        _revoke_membership(user)
        assert async_to_sync(provider.load_refresh_token)(CLIENT, token) is None

    def test_request_authentication_refuses_an_inactive_user(self, user, workspace):
        from mcp_server.mcp_app import _authenticate_via_oauth

        token = _signed_token(user)
        assert _authenticate_via_oauth(token) is not None

        _deactivate_user(user)

        assert _authenticate_via_oauth(token) is None


class TestClientOwner:
    def test_first_account_is_recorded_and_others_are_logged(self):
        _record_client_owner("client-9", "user-a", "org-a")
        with capture_logs() as logs:
            _record_client_owner("client-9", "user-b", "org-b")

        meta = cache.get(f"{CLIENT_META_PREFIX}client-9")
        assert meta["owner_user_id"] == "user-a"
        assert meta["owner_organization_id"] == "org-a"
        assert [entry["event"] for entry in logs] == [
            "oauth_client_used_by_another_account"
        ]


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
