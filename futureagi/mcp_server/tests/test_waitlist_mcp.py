# ruff: noqa: F811 -- shared waitlist fixtures
"""Launch waitlist on MCP: keys, OAuth bearers, consent and every token grant.

The only new check is the org gate; with the env off every path is today's.
"""

from __future__ import annotations

import json
import time

import pytest
from asgiref.sync import async_to_sync
from django.core.cache import cache
from mcp.server.auth.provider import TokenError
from mcp.shared.auth import OAuthClientInformationFull
from rest_framework.test import APIClient

from accounts.models.user import OrgApiKey
from accounts.models.workspace import Workspace
from accounts.tests.waitlist_fixtures import (  # noqa: F401
    gated_org,
    jwt_client,
    waitlist_on,
)
from mcp_server import mcp_app, oauth_provider
from mcp_server.models.connection import MCPConnection
from mcp_server.models.oauth_client import MCPOAuthClient
from mcp_server.models.oauth_code import MCPOAuthCode
from mcp_server.oauth_provider import (
    APPROVE_PREFIX,
    CLIENT_PREFIX,
    CODE_PREFIX,
    REFRESH_PREFIX,
    FutureAGIAuthorizationCode,
    FutureAGIOAuthProvider,
    FutureAGIRefreshToken,
)
from mcp_server.oauth_utils import (
    generate_oauth_token,
    generate_refresh_token,
    hash_client_secret,
)
from mcp_server.views.oauth import LEGACY_CODE_SESSION_PREFIX
from tfc.middleware.workspace_context import clear_workspace_context
from tfc.utils.error_codes import get_error_message

pytestmark = pytest.mark.django_db

MESSAGE = get_error_message("WAITLISTED")
CLIENT = OAuthClientInformationFull(
    client_id="waitlist-client", redirect_uris=["https://client.example.com/cb"]
)
LEGACY_SECRET = "waitlist-legacy-secret"
REDIRECT = "https://example.com/callback"


@pytest.fixture(autouse=True)
def _reset_context(monkeypatch):
    # Inside a test transaction the provider's connection recycling would close
    # the test's own connection.
    monkeypatch.setattr(oauth_provider, "close_old_connections", lambda: None)
    yield
    mcp_app._clear_context()
    clear_workspace_context()


@pytest.fixture
def gated_workspace(gated_org):
    return Workspace.no_workspace_objects.create(
        name="Waitlist workspace",
        organization=gated_org.organization,
        is_default=True,
        is_active=True,
        created_by=gated_org.user,
    )


def _user_key(gated_org, workspace) -> OrgApiKey:
    return OrgApiKey.no_workspace_objects.create(
        name="waitlist-mcp",
        organization=gated_org.organization,
        workspace=workspace,
        user=gated_org.user,
        type="mcp",
        enabled=True,
    )


def _bearer(gated_org, workspace) -> str:
    token, _ = generate_oauth_token(
        user_id=gated_org.user.id,
        org_id=gated_org.organization.id,
        workspace_id=workspace.id,
        client_id=CLIENT.client_id,
        scope=["evaluations"],
        session_hash=gated_org.user.get_session_auth_hash(),
    )
    return token


def _middleware(headers: dict[str, str]) -> tuple[int, dict]:
    """Run the MCP ASGI auth middleware; refusals return before the MCP app."""
    sent: list[dict] = []

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        sent.append(message)

    scope = {
        "type": "http",
        "method": "POST",
        "path": "/mcp",
        "headers": [(k.lower().encode(), v.encode()) for k, v in headers.items()],
    }
    async_to_sync(mcp_app._mcp_streamable_with_auth)(scope, receive, send)
    start = next(m for m in sent if m["type"] == "http.response.start")
    body = b"".join(
        m.get("body", b"") for m in sent if m["type"] == "http.response.body"
    )
    return start["status"], json.loads(body)


class TestApiKey:
    def test_disabled_system_key_is_waitlisted(self, gated_org):
        with pytest.raises(mcp_app.OrganizationWaitlisted):
            mcp_app._authenticate_and_set_context(
                gated_org.system_key.api_key, gated_org.system_key.secret_key
            )

    def test_enabled_user_key_is_waitlisted(self, gated_org, gated_workspace):
        key = _user_key(gated_org, gated_workspace)
        with pytest.raises(mcp_app.OrganizationWaitlisted):
            mcp_app._authenticate_and_set_context(key.api_key, key.secret_key)

    def test_middleware_answers_403_waitlisted(self, gated_org, gated_workspace):
        key = _user_key(gated_org, gated_workspace)
        status, body = _middleware(
            {"X-Api-Key": key.api_key, "X-Secret-Key": key.secret_key}
        )
        assert status == 403
        assert body == {
            "error": "access_denied",
            "error_description": MESSAGE,
            "code": "waitlisted",
        }

    def test_env_off_is_today(self, gated_org, gated_workspace, settings):
        settings.LAUNCH_WAITLIST_ENABLED = False
        system = gated_org.system_key
        assert (
            mcp_app._authenticate_and_set_context(system.api_key, system.secret_key)
            is None
        )
        key = _user_key(gated_org, gated_workspace)
        context = mcp_app._authenticate_and_set_context(key.api_key, key.secret_key)
        assert context is not None
        assert context.organization == gated_org.organization


class TestOAuthBearer:
    def test_bearer_is_waitlisted(self, gated_org, gated_workspace):
        with pytest.raises(mcp_app.OrganizationWaitlisted):
            mcp_app._authenticate_via_oauth(_bearer(gated_org, gated_workspace))

    def test_middleware_answers_403_waitlisted(self, gated_org, gated_workspace):
        token = _bearer(gated_org, gated_workspace)
        status, body = _middleware({"Authorization": f"Bearer {token}"})
        assert status == 403
        assert body["code"] == "waitlisted"

    def test_env_off_is_today(self, gated_org, gated_workspace, settings):
        settings.LAUNCH_WAITLIST_ENABLED = False
        context = mcp_app._authenticate_via_oauth(_bearer(gated_org, gated_workspace))
        assert context is not None
        assert context.organization == gated_org.organization


class TestConsent:
    def _store_approval(self) -> str:
        request_id = "waitlist-request"
        cache.set(
            f"{APPROVE_PREFIX}{request_id}",
            {
                "client_id": CLIENT.client_id,
                "client_name": "Client",
                "scopes": ["evaluations"],
                "code_challenge": "challenge",
                "redirect_uri": "https://client.example.com/cb",
                "redirect_uri_provided_explicitly": True,
                "resource": None,
                "state": "s",
            },
            600,
        )
        return request_id

    def test_approve_info_and_approve_are_waitlisted(self, gated_org):
        request_id = self._store_approval()
        client = jwt_client(gated_org.user, gated_org.organization)
        info = client.get(f"/mcp/oauth/approve-info/?request_id={request_id}")
        assert info.status_code == 403 and info.data["code"] == "waitlisted"
        approve = client.post(
            "/mcp/oauth/approve/",
            {"request_id": request_id, "approved": True},
            format="json",
        )
        assert approve.status_code == 403 and approve.data["code"] == "waitlisted"
        assert cache.get(f"{APPROVE_PREFIX}{request_id}") is not None

    def test_approve_view_refuses_even_if_auth_let_it_through(
        self, gated_org, monkeypatch
    ):
        """Defence in depth: the view's own check, before the approval is consumed."""
        monkeypatch.setattr(
            "accounts.authentication.enforce_waitlist_gate", lambda *a, **k: None
        )
        request_id = self._store_approval()
        client = jwt_client(gated_org.user, gated_org.organization)
        response = client.post(
            "/mcp/oauth/approve/",
            {"request_id": request_id, "approved": True},
            format="json",
        )
        assert response.status_code == 403
        assert response.data["code"] == "waitlisted"
        assert response.data["result"] == MESSAGE
        assert cache.get(f"{APPROVE_PREFIX}{request_id}") is not None


class TestProviderGrants:
    @pytest.fixture
    def provider(self):
        # A grant is only stored for a registered client.
        cache.set(
            f"{CLIENT_PREFIX}{CLIENT.client_id}", CLIENT.model_dump(mode="json"), 600
        )
        return FutureAGIOAuthProvider(frontend_url="https://app.example.com")

    def _code(self, gated_org, workspace=None) -> FutureAGIAuthorizationCode:
        code = FutureAGIAuthorizationCode(
            code="waitlist-code",
            scopes=["evaluations"],
            expires_at=time.time() + 600,
            client_id=CLIENT.client_id,
            code_challenge="challenge-value",
            redirect_uri="https://client.example.com/cb",
            redirect_uri_provided_explicitly=True,
            user_id=str(gated_org.user.id),
            organization_id=str(gated_org.organization.id),
            workspace_id=str(workspace.id) if workspace is not None else None,
            session_hash=gated_org.user.get_session_auth_hash(),
        )
        cache.set(f"{CODE_PREFIX}{code.code}", code.model_dump(mode="json"), 600)
        return code

    def _refresh(self, gated_org, workspace=None) -> FutureAGIRefreshToken:
        refresh = FutureAGIRefreshToken(
            token="waitlist-refresh",
            client_id=CLIENT.client_id,
            scopes=["evaluations"],
            user_id=str(gated_org.user.id),
            organization_id=str(gated_org.organization.id),
            workspace_id=str(workspace.id) if workspace is not None else None,
            session_hash=gated_org.user.get_session_auth_hash(),
        )
        cache.set(
            f"{REFRESH_PREFIX}{refresh.token}", refresh.model_dump(mode="json"), 600
        )
        return refresh

    def test_authorization_code_is_refused_and_not_consumed(
        self, provider, gated_org, gated_workspace
    ):
        code = self._code(gated_org, gated_workspace)
        with pytest.raises(TokenError) as refused:
            async_to_sync(provider.exchange_authorization_code)(CLIENT, code)
        assert refused.value.error == "invalid_grant"
        assert cache.get(f"{CODE_PREFIX}{code.code}") is not None

    def test_refresh_is_refused_and_not_rotated(
        self, provider, gated_org, gated_workspace
    ):
        refresh = self._refresh(gated_org, gated_workspace)
        with pytest.raises(TokenError) as refused:
            async_to_sync(provider.exchange_refresh_token)(
                CLIENT, refresh, ["evaluations"]
            )
        assert refused.value.error == "invalid_grant"
        assert cache.get(f"{REFRESH_PREFIX}{refresh.token}") is not None

    def test_env_off_grants_as_today(
        self, provider, gated_org, gated_workspace, settings
    ):
        settings.LAUNCH_WAITLIST_ENABLED = False
        issued = async_to_sync(provider.exchange_authorization_code)(
            CLIENT, self._code(gated_org, gated_workspace)
        )
        assert issued.access_token
        # A refresh is honoured only for the connection the grant created, so
        # refresh the token the exchange issued rather than a hand-made one.
        refresh = async_to_sync(provider.load_refresh_token)(
            CLIENT, issued.refresh_token
        )
        refreshed = async_to_sync(provider.exchange_refresh_token)(
            CLIENT, refresh, ["evaluations"]
        )
        assert refreshed.access_token


class TestLegacyTokenView:
    def _client(self) -> MCPOAuthClient:
        return MCPOAuthClient.objects.create(
            client_id="waitlist-legacy",
            client_secret_hash=hash_client_secret(LEGACY_SECRET),
            name="Legacy client",
            redirect_uris=[REDIRECT],
        )

    def _code(self, gated_org, workspace) -> MCPOAuthCode:
        code = MCPOAuthCode.objects.create(
            code="waitlist-legacy-code",
            client=self._client(),
            user=gated_org.user,
            organization=gated_org.organization,
            workspace=workspace,
            redirect_uri=REDIRECT,
            scope=["evaluations"],
        )
        cache.set(
            f"{LEGACY_CODE_SESSION_PREFIX}{code.code}",
            gated_org.user.get_session_auth_hash(),
            600,
        )
        return code

    def _refresh_token(self, gated_org, workspace) -> str:
        self._client()
        token = generate_refresh_token(
            user_id=gated_org.user.id,
            org_id=gated_org.organization.id,
            client_id="waitlist-legacy",
            scope=["evaluations"],
            session_hash=gated_org.user.get_session_auth_hash(),
        )
        MCPConnection.no_workspace_objects.create(
            user=gated_org.user,
            organization=gated_org.organization,
            workspace=workspace,
            oauth_refresh_token_encrypted=token,
        )
        return token

    @staticmethod
    def _post(body: dict):
        return APIClient().post(
            "/mcp/oauth/token/",
            {"client_id": "waitlist-legacy", "client_secret": LEGACY_SECRET, **body},
            format="json",
            REMOTE_ADDR="198.51.100.9",
        )

    def test_code_grant_is_refused_and_code_unused(self, gated_org, gated_workspace):
        code = self._code(gated_org, gated_workspace)
        response = self._post(
            {
                "grant_type": "authorization_code",
                "code": code.code,
                "redirect_uri": REDIRECT,
            }
        )
        assert response.status_code == 400
        assert response.data["error"] == "invalid_grant"
        code.refresh_from_db()
        assert code.used is False

    def test_refresh_grant_is_refused(self, gated_org, gated_workspace):
        token = self._refresh_token(gated_org, gated_workspace)
        response = self._post({"grant_type": "refresh_token", "refresh_token": token})
        assert response.status_code == 400
        assert response.data["error"] == "invalid_grant"

    def test_env_off_refresh_is_today(self, gated_org, gated_workspace, settings):
        """With the switch off, active users refresh and deactivated users stay refused."""
        settings.LAUNCH_WAITLIST_ENABLED = False
        token = self._refresh_token(gated_org, gated_workspace)
        response = self._post({"grant_type": "refresh_token", "refresh_token": token})
        assert response.status_code == 200
        assert response.data["access_token"]

        gated_org.user.is_active = False
        gated_org.user.save(update_fields=["is_active"])
        refused = self._post(
            {
                "grant_type": "refresh_token",
                "refresh_token": response.data["refresh_token"],
            }
        )
        assert refused.status_code == 400
        assert refused.data["error"] == "invalid_grant"

    def test_env_off_code_grant_is_today(self, gated_org, gated_workspace, settings):
        settings.LAUNCH_WAITLIST_ENABLED = False
        code = self._code(gated_org, gated_workspace)
        response = self._post(
            {
                "grant_type": "authorization_code",
                "code": code.code,
                "redirect_uri": REDIRECT,
            }
        )
        assert response.status_code == 200
